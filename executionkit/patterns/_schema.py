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
    Annotated,
    Any,
    Literal,
    NotRequired,
    Required,
    TypeGuard,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from executionkit.patterns._tool_dispatch import (
    _jsonschema_available,
    _matches_json_type,
    _schema_needs_tier_b,
    _subset_validate_tool_args,
)

StructuredValue = dict[str, Any] | list[Any]
SchemaHydrator = Callable[[StructuredValue], tuple[Any, str | None]]

_DEFAULT_SCHEMA_NAME = "structured_output"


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


def _is_dataclass_type(obj: Any) -> TypeGuard[type[Any]]:
    """Return True if *obj* is a dataclass class (not an instance)."""
    return isinstance(obj, type) and dataclasses.is_dataclass(obj)


def _unwrap_annotated(tp: Any) -> Any:
    """Strip ``Annotated[T, ...]``, ``Required[T]``, and ``NotRequired[T]``."""
    while True:
        origin = get_origin(tp)
        if origin in (Annotated, Required, NotRequired):
            args = get_args(tp)
            if not args:
                raise TypeError(f"Unsupported bare {origin!r} annotation")
            tp = args[0]
        else:
            return tp


def _literal_value_json_type(value: Any) -> str:
    """Return the JSON Schema primitive type name for a Literal/Enum value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    raise TypeError(
        f"Unsupported Literal/Enum value {value!r} of type {type(value).__name__}; "
        "only JSON primitive values (str, int, float, bool, None) are supported."
    )


def _enum_schema(values: Sequence[Any]) -> dict[str, Any]:
    """Build a JSON Schema enum dict for homogeneous or mixed primitive values."""
    if not values:
        raise ValueError("Enum/Literal schema must contain at least one value.")
    type_names = {_literal_value_json_type(v) for v in values}
    schema: dict[str, Any] = {"enum": list(values)}
    if len(type_names) == 1:
        schema["type"] = next(iter(type_names))
    return schema


def _resolve_type_hints(cls: type[Any]) -> dict[str, Any]:
    """Resolve type hints for *cls*, raising a clear TypeError on failure."""
    try:
        return get_type_hints(cls, include_extras=True)
    except Exception as exc:
        raise TypeError(
            f"Could not resolve type annotations for {cls.__name__!r}: {exc}"
        ) from exc


def _annotation_to_json_schema(
    tp: Any,
    *,
    strict: bool,
    seen: frozenset[type[Any]],
) -> dict[str, Any]:
    """Convert a Python type annotation into a JSON Schema dictionary."""
    tp = _unwrap_annotated(tp)

    if tp is Any or tp is object:
        raise TypeError(
            f"Unsupported type annotation {tp!r} in structured schema: "
            "use a concrete JSON-compatible type."
        )

    if tp is str:
        return {"type": "string"}
    if tp is bool:
        return {"type": "boolean"}
    if tp is int:
        return {"type": "integer"}
    if tp is float:
        return {"type": "number"}
    if tp is None or tp is types.NoneType:
        return {"type": "null"}

    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return _enum_schema([member.value for member in tp])

    if _is_dataclass_type(tp):
        return _dataclass_to_json_schema(tp, strict=strict, seen=seen)

    if is_typeddict(tp):
        return _typeddict_to_json_schema(tp, strict=strict, seen=seen)

    origin = get_origin(tp)
    args = get_args(tp)

    if origin is Literal:
        return _enum_schema(args)

    if origin in (Union, types.UnionType):
        if not args:
            raise TypeError(f"Unsupported empty Union annotation: {tp!r}")
        variants = [
            _annotation_to_json_schema(arg, strict=strict, seen=seen) for arg in args
        ]
        return {"anyOf": variants}

    if origin in (list, Sequence):
        if len(args) != 1:
            raise TypeError(
                f"Unsupported container annotation {tp!r}: "
                "specify an element type such as list[str]."
            )
        return {
            "type": "array",
            "items": _annotation_to_json_schema(args[0], strict=strict, seen=seen),
        }

    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            return {
                "type": "array",
                "items": _annotation_to_json_schema(args[0], strict=strict, seen=seen),
            }
        raise TypeError(
            f"Unsupported tuple annotation {tp!r}: "
            "only variable-length tuples like tuple[str, ...] are supported."
        )

    raise TypeError(
        f"Unsupported type annotation {tp!r} in structured schema: "
        "supported types are str, int, float, bool, None, Literal, Enum, "
        "list[T], tuple[T, ...], Union/Optional, dataclass, and TypedDict."
    )


def _dataclass_to_json_schema(
    cls: type[Any],
    *,
    strict: bool,
    seen: frozenset[type[Any]],
) -> dict[str, Any]:
    """Convert a stdlib ``dataclass`` type into a JSON Schema object."""
    if cls in seen:
        raise ValueError(
            f"Recursive dataclass schema is not supported: {cls.__name__!r}"
        )
    next_seen = seen | {cls}
    hints = _resolve_type_hints(cls)
    properties: dict[str, Any] = {}
    required: list[str] = []

    for dc_field in dataclasses.fields(cls):
        if not dc_field.init:
            continue
        if dc_field.name not in hints:
            raise TypeError(
                f"Dataclass {cls.__name__!r} field {dc_field.name!r} "
                "is missing a type annotation."
            )
        properties[dc_field.name] = _annotation_to_json_schema(
            hints[dc_field.name], strict=strict, seen=next_seen
        )
        has_default = (
            dc_field.default is not dataclasses.MISSING
            or dc_field.default_factory is not dataclasses.MISSING
        )
        if strict or not has_default:
            required.append(dc_field.name)

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _typeddict_required_keys(
    cls: type[Any], hints: Mapping[str, Any]
) -> frozenset[str]:
    """Compute required keys for a ``TypedDict`` (including PEP 563 annotations)."""
    required_keys: set[str] = set(getattr(cls, "__required_keys__", frozenset()))
    for key, annotation in hints.items():
        tp = annotation
        while get_origin(tp) is Annotated:
            tp = get_args(tp)[0]
        origin = get_origin(tp)
        if origin is Required:
            required_keys.add(key)
        elif origin is NotRequired:
            required_keys.discard(key)
    return frozenset(required_keys)


def _typeddict_to_json_schema(
    cls: type[Any],
    *,
    strict: bool,
    seen: frozenset[type[Any]],
) -> dict[str, Any]:
    """Convert a ``TypedDict`` class into a JSON Schema object."""
    if cls in seen:
        raise ValueError(
            f"Recursive TypedDict schema is not supported: {cls.__name__!r}"
        )
    next_seen = seen | {cls}
    hints = _resolve_type_hints(cls)
    required_keys = _typeddict_required_keys(cls, hints)
    properties: dict[str, Any] = {}
    required: list[str] = []

    for key, annotation in hints.items():
        properties[key] = _annotation_to_json_schema(
            annotation, strict=strict, seen=next_seen
        )
        if strict or key in required_keys:
            required.append(key)

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def type_to_json_schema(cls: type[Any], *, strict: bool = True) -> dict[str, Any]:
    """Convert a ``dataclass`` or ``TypedDict`` type to a JSON Schema dict.

    Raises:
        TypeError: If *cls* is not a supported schema type or contains an
            unsupported field annotation.
        ValueError: If *cls* contains a recursive cycle or an empty Enum.
    """
    if _is_dataclass_type(cls):
        return _dataclass_to_json_schema(cls, strict=strict, seen=frozenset())
    if is_typeddict(cls):
        return _typeddict_to_json_schema(cls, strict=strict, seen=frozenset())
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
) -> tuple[Any, str | None]:
    """Validate *value* against Python annotation *tp* and return hydrated value."""
    tp = _unwrap_annotated(tp)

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
        return _hydrate_dataclass(value, tp, path)

    if is_typeddict(tp):
        return _hydrate_typeddict(value, tp, path)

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
            hydrated, err = _validate_and_hydrate_value(value, arm, path)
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
                item, elem_type, f"{path}[{idx}]"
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
                item, elem_type, f"{path}[{idx}]"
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
) -> tuple[Any, str | None]:
    """Validate a JSON object and construct a ``dataclass`` instance."""
    if not isinstance(value, dict):
        return (
            None,
            f"{path}: expected JSON object for {cls.__name__}, "
            f"got {type(value).__name__}",
        )

    hints = _resolve_type_hints(cls)
    init_fields = [f for f in dataclasses.fields(cls) if f.init]
    field_names = {f.name for f in init_fields}

    for key in value:
        if key not in field_names:
            return (
                None,
                f"{path}: unexpected field {key!r} for {cls.__name__} "
                "(additionalProperties is false)",
            )

    kwargs: dict[str, Any] = {}
    for dc_field in init_fields:
        if dc_field.name not in value:
            has_default = (
                dc_field.default is not dataclasses.MISSING
                or dc_field.default_factory is not dataclasses.MISSING
            )
            if has_default:
                continue
            return (
                None,
                f"{path}: missing required field {dc_field.name!r} for {cls.__name__}",
            )
        field_path = f"{path}.{dc_field.name}" if path != "$" else dc_field.name
        hydrated, err = _validate_and_hydrate_value(
            value[dc_field.name], hints[dc_field.name], field_path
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
) -> tuple[Any, str | None]:
    """Validate a JSON object against a ``TypedDict`` definition."""
    if not isinstance(value, dict):
        return (
            None,
            f"{path}: expected JSON object for {cls.__name__}, "
            f"got {type(value).__name__}",
        )

    hints = _resolve_type_hints(cls)
    required_keys = _typeddict_required_keys(cls, hints)

    for key in value:
        if key not in hints:
            return (
                None,
                f"{path}: unexpected field {key!r} for {cls.__name__} "
                "(additionalProperties is false)",
            )

    for key in required_keys:
        if key not in value:
            return None, f"{path}: missing required field {key!r} for {cls.__name__}"

    hydrated_dict: dict[str, Any] = {}
    for key, raw_item in value.items():
        field_path = f"{path}.{key}" if path != "$" else key
        hydrated, err = _validate_and_hydrate_value(raw_item, hints[key], field_path)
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
        json_schema = type_to_json_schema(dc_cls, strict=strict)
        default_name = dc_cls.__name__

        def _hydrate_dc(value: StructuredValue) -> tuple[Any, str | None]:
            return _hydrate_dataclass(value, dc_cls, "$")

        hydrator = _hydrate_dc

    elif isinstance(schema, type) and is_typeddict(schema):
        td_cls: type[Any] = schema
        json_schema = type_to_json_schema(td_cls, strict=strict)
        default_name = td_cls.__name__

        def _hydrate_td(value: StructuredValue) -> tuple[Any, str | None]:
            return _hydrate_typeddict(value, td_cls, "$")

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
