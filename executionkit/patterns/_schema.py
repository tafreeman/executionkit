"""Private schema conversion, validation, and hydration helpers for ``structured()``.

Keeps ExecutionKit dependency-free (ADR-004):

* Stdlib ``dataclass`` and ``TypedDict`` types are converted to OpenAI-compatible
  JSON Schema objects and validated/hydrated using only the Python standard library.
* Pydantic v2 models are supported purely by duck typing (``model_json_schema``
  and ``model_validate``) without ever importing ``pydantic``.
* Raw JSON Schema ``Mapping`` objects reuse the Tier A / optional Tier B
  validation pattern from :mod:`executionkit.patterns._tool_dispatch`.
"""

from __future__ import annotations

import dataclasses
import enum
import logging
import types
from collections.abc import Callable, Mapping, Sequence
from typing import (
    Any,
    Literal,
    Union,
    get_args,
    get_origin,
    is_typeddict,
)

from executionkit._json_schema import (
    _dataclass_to_json_schema,
    _extract_annotated,
    _get_cached_object_meta,
    _is_dataclass_type,
    _ObjectMeta,
    _SchemaCompilerOptions,
    _typeddict_to_json_schema,
)
from executionkit.patterns._tool_dispatch import (
    _jsonschema_available,
    _matches_json_type,
    _schema_needs_tier_b,
    _subset_validate_tool_args,
)

_STRUCTURED_SUPPORTED_TYPES = (
    "str, int, float, bool, None, Literal, Enum, "
    "list[T], tuple[T, ...], Union/Optional, dataclass, and TypedDict."
)


def _structured_schema_options(strict: bool) -> _SchemaCompilerOptions:
    """Return shared compiler options matching structured output semantics."""
    return _SchemaCompilerOptions(
        strict=strict,
        collect_descriptions=False,
        allow_mapping=False,
        allow_any_items=False,
        emit_defaults=False,
        cache_object_meta=True,
        error_context="structured schema",
        supported_types_summary=_STRUCTURED_SUPPORTED_TYPES,
    )


StructuredValue = dict[str, Any] | list[Any]
StructuredValidator = Callable[[StructuredValue], str | None | bool]
"""Return ``None``, ``True``, or ``""`` to accept a value; otherwise return
``False`` or an error string to trigger repair."""
SchemaHydrator = Callable[[StructuredValue], tuple[Any, str | None]]

_DEFAULT_SCHEMA_NAME = "structured_output"


def normalize_validation_error(result: str | None | bool) -> str | None:
    """Normalize a validator return value into ``None`` (valid) or an error message."""
    if result in (None, "", True):
        return None
    if result is False:
        return "Validator rejected the structured output."
    return str(result)


@dataclasses.dataclass(frozen=True, slots=True)
class _ResolvedSchema:
    """Normalized schema handling plan built before any provider call."""

    schema_name: str | None
    response_format: dict[str, Any] | None
    validate_and_hydrate: SchemaHydrator


def _is_pydantic_v2_model(obj: Any) -> bool:
    """Return True if *obj* duck-types as a Pydantic v2 model class."""
    return (
        isinstance(obj, type)
        and callable(getattr(obj, "model_json_schema", None))
        and callable(getattr(obj, "model_validate", None))
    )


def type_to_json_schema(
    cls: type[Any],
    *,
    strict: bool = True,
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a ``dataclass`` or ``TypedDict`` type to a JSON Schema dict.

    Raises:
        TypeError: If *cls* is not a supported schema type or contains an
            unsupported field annotation.
        ValueError: If *cls* contains a recursive cycle or an empty Enum.
    """
    options = _structured_schema_options(strict)
    if _is_dataclass_type(cls):
        return _dataclass_to_json_schema(
            cls, seen=frozenset(), options=options, object_meta=object_meta
        )
    if is_typeddict(cls):
        return _typeddict_to_json_schema(
            cls, seen=frozenset(), options=options, object_meta=object_meta
        )
    raise TypeError(f"Expected a dataclass or TypedDict type, got {cls!r}.")


def _literal_matches(value: Any, allowed: Any) -> bool:
    """Compare *value* to a Literal/Enum constant without bool/int confusion."""
    if isinstance(allowed, bool) or isinstance(value, bool):
        return type(value) is type(allowed) and value == allowed
    return bool(value == allowed)


def _validate_and_hydrate_value(
    value: Any,
    tp: Any,
    path: str,
    *,
    object_meta: Mapping[type[Any], _ObjectMeta] | None = None,
) -> tuple[Any, str | None]:
    """Validate *value* against Python annotation *tp* and return hydrated value."""
    tp, _ = _extract_annotated(tp, collect_descriptions=False)

    if tp is None or tp is types.NoneType:
        if value is None:
            return None, None
        return None, f"{path}: expected null, got {type(value).__name__}"

    if tp is bool:
        if isinstance(value, bool):
            return value, None
        return None, f"{path}: expected boolean, got {type(value).__name__}"

    if tp is int:
        if isinstance(value, bool):
            return None, f"{path}: expected integer, got bool"
        if isinstance(value, int):
            return value, None
        if isinstance(value, float) and value.is_integer():
            return int(value), None
        return None, f"{path}: expected integer, got {type(value).__name__}"

    if tp is float:
        if isinstance(value, bool):
            return None, f"{path}: expected number, got bool"
        if isinstance(value, (int, float)):
            return float(value), None
        return None, f"{path}: expected number, got {type(value).__name__}"

    if tp is str:
        if isinstance(value, str):
            return value, None
        return None, f"{path}: expected string, got {type(value).__name__}"

    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        for member in tp:
            if _literal_matches(value, member.value):
                return member, None
        allowed = [member.value for member in tp]
        return None, f"{path}: value {value!r} is not one of {allowed!r}"

    if _is_dataclass_type(tp):
        return _hydrate_dataclass(value, tp, path, object_meta=object_meta)

    if is_typeddict(tp):
        return _hydrate_typeddict(value, tp, path, object_meta=object_meta)

    origin = get_origin(tp)
    args = get_args(tp)

    if origin is Literal:
        for allowed_value in args:
            if _literal_matches(value, allowed_value):
                return allowed_value, None
        return None, f"{path}: value {value!r} is not one of {list(args)!r}"

    if origin in (Union, types.UnionType):
        errors: list[str] = []
        for arm in args:
            hydrated, err = _validate_and_hydrate_value(
                value, arm, path, object_meta=object_meta
            )
            if err is None:
                return hydrated, None
            errors.append(err)
        joined = "; ".join(errors)
        return None, f"{path}: value did not match any allowed type ({joined})"

    if origin in (list, Sequence):
        if not isinstance(value, list):
            return None, f"{path}: expected array, got {type(value).__name__}"
        elem_type = args[0]
        hydrated_items: list[Any] = []
        for idx, item in enumerate(value):
            hydrated_item, err = _validate_and_hydrate_value(
                item, elem_type, f"{path}[{idx}]", object_meta=object_meta
            )
            if err is not None:
                return None, err
            hydrated_items.append(hydrated_item)
        return hydrated_items, None

    if origin is tuple and len(args) == 2 and args[1] is Ellipsis:
        if not isinstance(value, list):
            return None, f"{path}: expected array, got {type(value).__name__}"
        elem_type = args[0]
        hydrated_tuple: list[Any] = []
        for idx, item in enumerate(value):
            hydrated_item, err = _validate_and_hydrate_value(
                item, elem_type, f"{path}[{idx}]", object_meta=object_meta
            )
            if err is not None:
                return None, err
            hydrated_tuple.append(hydrated_item)
        return tuple(hydrated_tuple), None

    return None, f"{path}: unsupported target type {tp!r}"


def _hydrate_dataclass(
    value: Any,
    cls: type[Any],
    path: str,
    *,
    object_meta: Mapping[type[Any], _ObjectMeta] | None = None,
) -> tuple[Any, str | None]:
    """Validate a JSON object and construct a ``dataclass`` instance."""
    if not isinstance(value, dict):
        return (
            None,
            f"{path}: expected JSON object for {cls.__name__}, "
            f"got {type(value).__name__}",
        )

    meta = (
        object_meta.get(cls) if object_meta is not None else None
    ) or _get_cached_object_meta(cls)
    hints = meta.hints
    field_names = meta.allowed_keys

    for key in value:
        if key not in field_names:
            return (
                None,
                f"{path}: unexpected field {key!r} for {cls.__name__} "
                "(additionalProperties is false)",
            )

    kwargs: dict[str, Any] = {}
    for dc_field in meta.init_fields:
        if dc_field.name not in value:
            if dc_field.has_default:
                continue
            return (
                None,
                f"{path}: missing required field {dc_field.name!r} for {cls.__name__}",
            )
        field_path = f"{path}.{dc_field.name}" if path != "$" else dc_field.name
        hydrated, err = _validate_and_hydrate_value(
            value[dc_field.name],
            hints[dc_field.name],
            field_path,
            object_meta=object_meta,
        )
        if err is not None:
            return None, err
        kwargs[dc_field.name] = hydrated

    try:
        return cls(**kwargs), None
    except (TypeError, ValueError) as exc:
        return None, f"{path}: failed to construct {cls.__name__}: {exc}"


def _hydrate_typeddict(
    value: Any,
    cls: type[Any],
    path: str,
    *,
    object_meta: Mapping[type[Any], _ObjectMeta] | None = None,
) -> tuple[Any, str | None]:
    """Validate a JSON object against a ``TypedDict`` definition."""
    if not isinstance(value, dict):
        return (
            None,
            f"{path}: expected JSON object for {cls.__name__}, "
            f"got {type(value).__name__}",
        )

    meta = (
        object_meta.get(cls) if object_meta is not None else None
    ) or _get_cached_object_meta(cls)
    hints = meta.hints
    allowed_keys = meta.allowed_keys

    for key in value:
        if key not in allowed_keys:
            return (
                None,
                f"{path}: unexpected field {key!r} for {cls.__name__} "
                "(additionalProperties is false)",
            )

    for key in meta.required_keys:
        if key not in value:
            return None, f"{path}: missing required field {key!r} for {cls.__name__}"

    hydrated_dict: dict[str, Any] = {}
    for key, raw_item in value.items():
        field_path = f"{path}.{key}" if path != "$" else key
        hydrated, err = _validate_and_hydrate_value(
            raw_item, hints[key], field_path, object_meta=object_meta
        )
        if err is not None:
            return None, err
        hydrated_dict[key] = hydrated

    return hydrated_dict, None


def _validate_raw_json_schema(
    raw_schema: Mapping[str, Any],
    value: StructuredValue,
    *,
    jsonschema_available: Callable[[], bool] | None = None,
) -> str | None:
    """Validate *value* against a raw JSON Schema dict (Tier A + optional Tier B)."""
    declared_type = raw_schema.get("type")
    if isinstance(declared_type, str) and declared_type in ("object", "array"):
        if not _matches_json_type(value, declared_type):
            return (
                f"Root value expected type {declared_type!r}, "
                f"got {type(value).__name__}"
            )
    elif isinstance(declared_type, list):
        known = [t for t in declared_type if isinstance(t, str)]
        if known and not any(_matches_json_type(value, t) for t in known):
            expected = " or ".join(repr(t) for t in known)
            return f"Root value expected type {expected}, got {type(value).__name__}"

    if isinstance(value, dict):
        tier_a_error = _subset_validate_tool_args(raw_schema, value)
        if tier_a_error is not None:
            return tier_a_error

    has_jsonschema = (
        _jsonschema_available()
        if jsonschema_available is None
        else jsonschema_available()
    )
    if has_jsonschema:
        import jsonschema  # local import: optional [jsonschema] extra

        try:
            instance: Any = dict(value) if isinstance(value, dict) else list(value)
            jsonschema.validate(instance=instance, schema=dict(raw_schema))
        except jsonschema.ValidationError as exc:
            return str(exc.message)
        except jsonschema.SchemaError as exc:
            logging.getLogger(__name__).warning(
                "Invalid structured output JSON Schema; skipping jsonschema: %s",
                exc.message,
            )
        return None

    if _schema_needs_tier_b(raw_schema):
        return (
            "Schema uses a constraint the built-in validator cannot check "
            "(e.g. nested objects, items, enum, minimum/maximum, pattern) "
            "and the optional 'jsonschema' package is not installed; install it "
            "with 'pip install executionkit[jsonschema]' to validate this schema."
        )

    return None


def _build_json_schema_response_format(
    *,
    name: str,
    strict: bool,
    json_schema: dict[str, Any],
) -> dict[str, Any]:
    """Build an OpenAI ``response_format`` payload of type ``json_schema``."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "strict": strict,
            "schema": json_schema,
        },
    }


def _extract_response_format_name(response_format: Mapping[str, Any]) -> str | None:
    """Extract ``json_schema.name`` from an explicit ``response_format`` mapping."""
    if response_format.get("type") != "json_schema":
        return None
    inner = response_format.get("json_schema")
    if isinstance(inner, Mapping):
        name = inner.get("name")
        if isinstance(name, str) and name:
            return name
    return None


def resolve_schema(
    schema: type[Any] | Mapping[str, Any] | None,
    *,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
) -> _ResolvedSchema:
    """Validate schema arguments and build the ``response_format`` + hydrator plan.

    Raises:
        TypeError: If *schema*, *schema_name*, or *response_format* has an
            unsupported type or contains unsupported Python type annotations.
        ValueError: If *schema_name* is empty or a dataclass/TypedDict schema
            is recursive or empty.
    """
    if schema_name is not None and (
        not isinstance(schema_name, str) or not schema_name.strip()
    ):
        raise ValueError("schema_name must be a non-empty string when provided.")

    if (
        response_format is not None
        and response_format is not False
        and not isinstance(response_format, Mapping)
    ):
        raise TypeError(
            "response_format must be a mapping, False, or None, "
            f"got {type(response_format).__name__}."
        )

    explicit_rf: dict[str, Any] | None = (
        dict(response_format) if isinstance(response_format, Mapping) else None
    )
    disable_rf = response_format is False

    if schema is None:
        resolved_name = (
            schema_name
            if schema_name is not None
            else (
                _extract_response_format_name(explicit_rf)
                if explicit_rf is not None
                else None
            )
        )
        return _ResolvedSchema(
            schema_name=resolved_name,
            response_format=explicit_rf,
            validate_and_hydrate=lambda value: (value, None),
        )

    json_schema: dict[str, Any]
    hydrator: SchemaHydrator
    default_name: str

    if _is_pydantic_v2_model(schema):
        model_cls: Any = schema
        raw_exported = model_cls.model_json_schema()
        if not isinstance(raw_exported, Mapping):
            raise TypeError(
                f"{model_cls.__name__}.model_json_schema() must return a mapping."
            )
        json_schema = dict(raw_exported)
        default_name = model_cls.__name__

        def _hydrate_pydantic(value: StructuredValue) -> tuple[Any, str | None]:
            try:
                return model_cls.model_validate(value), None
            except (ValueError, TypeError) as exc:
                return None, str(exc)

        hydrator = _hydrate_pydantic

    elif _is_dataclass_type(schema):
        dc_cls: type[Any] = schema
        object_meta: dict[type[Any], _ObjectMeta] = {}
        json_schema = type_to_json_schema(
            dc_cls, strict=strict, object_meta=object_meta
        )
        frozen_object_meta: Mapping[type[Any], _ObjectMeta] = types.MappingProxyType(
            object_meta
        )
        default_name = dc_cls.__name__

        def _hydrate_dc(value: StructuredValue) -> tuple[Any, str | None]:
            return _hydrate_dataclass(
                value, dc_cls, "$", object_meta=frozen_object_meta
            )

        hydrator = _hydrate_dc

    elif isinstance(schema, type) and is_typeddict(schema):
        td_cls: type[Any] = schema
        object_meta = {}
        json_schema = type_to_json_schema(
            td_cls, strict=strict, object_meta=object_meta
        )
        frozen_object_meta = types.MappingProxyType(object_meta)
        default_name = td_cls.__name__

        def _hydrate_td(value: StructuredValue) -> tuple[Any, str | None]:
            return _hydrate_typeddict(
                value, td_cls, "$", object_meta=frozen_object_meta
            )

        hydrator = _hydrate_td

    elif isinstance(schema, Mapping):
        raw_schema = dict(schema)
        json_schema = raw_schema
        title = raw_schema.get("title")
        default_name = (
            title if isinstance(title, str) and title.strip() else _DEFAULT_SCHEMA_NAME
        )

        def _validate_raw(value: StructuredValue) -> tuple[Any, str | None]:
            err = _validate_raw_json_schema(raw_schema, value)
            if err is not None:
                return None, err
            return value, None

        hydrator = _validate_raw

    else:
        raise TypeError(
            "schema must be a dataclass type, TypedDict type, Pydantic v2 model "
            f"class, or JSON Schema mapping, got {schema!r}."
        )

    final_name = schema_name if schema_name is not None else default_name
    final_rf: dict[str, Any] | None
    if explicit_rf is not None:
        final_rf = explicit_rf
    elif disable_rf:
        final_rf = None
    else:
        final_rf = _build_json_schema_response_format(
            name=final_name,
            strict=strict,
            json_schema=json_schema,
        )

    return _ResolvedSchema(
        schema_name=final_name,
        response_format=final_rf,
        validate_and_hydrate=hydrator,
    )
