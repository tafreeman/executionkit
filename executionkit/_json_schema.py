"""Private stdlib-only Python type annotation to JSON Schema compiler.

Shared by :mod:`executionkit._tool_schema` (tool parameter schemas) and
:mod:`executionkit.patterns._schema` (structured output schemas) so both
surfaces stay aligned while keeping ExecutionKit dependency-free (ADR-004).
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import json
import types
import weakref
from collections.abc import Mapping, Sequence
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


@dataclasses.dataclass(frozen=True, slots=True)
class _SchemaCompilerOptions:
    """Behavioral options controlling JSON Schema compilation."""

    strict: bool = False
    collect_descriptions: bool = False
    allow_mapping: bool = False
    allow_any_items: bool = False
    emit_defaults: bool = False
    cache_object_meta: bool = False
    error_context: str = "schema"
    supported_types_summary: str = (
        "str, int, float, bool, None, Literal, Enum, "
        "list[T], tuple[T, ...], Union/Optional, dataclass, and TypedDict."
    )


def _is_dataclass_type(obj: Any) -> TypeGuard[type[Any]]:
    """Return True if *obj* is a dataclass class (not an instance)."""
    return isinstance(obj, type) and dataclasses.is_dataclass(obj)


def _extract_annotated(
    tp: Any,
    *,
    collect_descriptions: bool = True,
) -> tuple[Any, str | None]:
    """Unwrap ``Annotated``/``Required``/``NotRequired`` and collect string metadata."""
    descriptions: list[str] = []
    while True:
        origin = get_origin(tp)
        if origin is Annotated:
            args = get_args(tp)
            if not args:
                if collect_descriptions:
                    raise TypeError("Unsupported bare Annotated annotation")
                raise TypeError(f"Unsupported bare {origin!r} annotation")
            tp = args[0]
            if collect_descriptions:
                for meta in args[1:]:
                    if isinstance(meta, str):
                        stripped = meta.strip()
                        if stripped:
                            descriptions.append(stripped)
        elif origin in (Required, NotRequired):
            args = get_args(tp)
            if not args:
                raise TypeError(f"Unsupported bare {origin!r} annotation")
            tp = args[0]
        else:
            break
    description = " ".join(descriptions) if descriptions else None
    return tp, description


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


@dataclasses.dataclass(frozen=True, slots=True)
class _DataclassFieldMeta:
    """Precomputed ``init=True`` field metadata for a dataclass."""

    name: str
    has_default: bool
    default: Any = dataclasses.MISSING


@dataclasses.dataclass(frozen=True, slots=True)
class _ObjectMeta:
    """Precomputed field hints and key sets for a dataclass or TypedDict."""

    hints: Mapping[str, Any]
    allowed_keys: frozenset[str]
    required_keys: frozenset[str] = frozenset()
    init_fields: tuple[_DataclassFieldMeta, ...] = ()


_OBJECT_META_CACHE: weakref.WeakKeyDictionary[type[Any], _ObjectMeta] = (
    weakref.WeakKeyDictionary()
)


def _resolve_type_hints(cls: type[Any]) -> dict[str, Any]:
    """Resolve type hints for *cls*, raising a clear TypeError on failure."""
    try:
        return get_type_hints(cls, include_extras=True)
    except Exception as exc:
        raise TypeError(
            f"Could not resolve type annotations for {cls.__name__!r}: {exc}"
        ) from exc


def _resolve_object_meta(cls: type[Any]) -> _ObjectMeta:
    """Resolve and package immutable hints and key sets for a dataclass or TypedDict."""
    hints = _resolve_type_hints(cls)
    if _is_dataclass_type(cls):
        init_fields = tuple(
            _DataclassFieldMeta(
                name=dc_field.name,
                has_default=(
                    dc_field.default is not dataclasses.MISSING
                    or dc_field.default_factory is not dataclasses.MISSING
                ),
                default=dc_field.default,
            )
            for dc_field in dataclasses.fields(cls)
            if dc_field.init
        )
        return _ObjectMeta(
            hints=types.MappingProxyType(hints),
            allowed_keys=frozenset(f.name for f in init_fields),
            required_keys=frozenset(f.name for f in init_fields if not f.has_default),
            init_fields=init_fields,
        )
    required_keys = (
        _typeddict_required_keys(cls, hints) if is_typeddict(cls) else frozenset()
    )
    return _ObjectMeta(
        hints=types.MappingProxyType(hints),
        allowed_keys=frozenset(hints),
        required_keys=required_keys,
    )


def _get_cached_object_meta(cls: type[Any]) -> _ObjectMeta:
    """Return cached immutable reflection metadata for *cls*, computing on miss."""
    try:
        cached = _OBJECT_META_CACHE.get(cls)
    except TypeError:
        cached = None
    if cached is not None:
        return cached
    meta = _resolve_object_meta(cls)
    with contextlib.suppress(TypeError):
        _OBJECT_META_CACHE[cls] = meta
    return meta


def _json_serializable_default(value: Any) -> tuple[bool, Any]:
    """Return ``(True, json_value)`` if *value* is JSON-serializable."""
    candidate = value.value if isinstance(value, enum.Enum) else value
    try:
        json.dumps(candidate, allow_nan=False)
    except (TypeError, ValueError):
        return False, None
    return True, candidate


def _annotation_to_json_schema(
    tp: Any,
    *,
    seen: frozenset[type[Any]],
    options: _SchemaCompilerOptions,
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a Python type annotation into a JSON Schema dictionary."""
    base_tp, annotated_desc = _extract_annotated(
        tp, collect_descriptions=options.collect_descriptions
    )
    schema = _base_annotation_to_json_schema(
        base_tp, seen=seen, options=options, object_meta=object_meta
    )
    if annotated_desc is not None and "description" not in schema:
        schema = {**schema, "description": annotated_desc}
    return schema


def _base_annotation_to_json_schema(
    tp: Any,
    *,
    seen: frozenset[type[Any]],
    options: _SchemaCompilerOptions,
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert an unwrapped Python type annotation into a JSON Schema dict."""
    if tp is Any or tp is object:
        raise TypeError(
            f"Unsupported type annotation {tp!r} in {options.error_context}: "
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
        return _dataclass_to_json_schema(
            tp, seen=seen, options=options, object_meta=object_meta
        )

    if is_typeddict(tp):
        return _typeddict_to_json_schema(
            tp, seen=seen, options=options, object_meta=object_meta
        )

    origin = get_origin(tp)
    args = get_args(tp)

    if origin is Literal:
        return _enum_schema(args)

    if origin in (Union, types.UnionType):
        if not args:
            raise TypeError(f"Unsupported empty Union annotation: {tp!r}")
        variants = [
            _annotation_to_json_schema(
                arg, seen=seen, options=options, object_meta=object_meta
            )
            for arg in args
        ]
        return {"anyOf": variants}

    if origin in (list, Sequence):
        if len(args) != 1:
            raise TypeError(
                f"Unsupported container annotation {tp!r}: "
                "specify an element type such as list[str]."
            )
        if options.allow_any_items and args[0] is Any:
            return {"type": "array"}
        return {
            "type": "array",
            "items": _annotation_to_json_schema(
                args[0], seen=seen, options=options, object_meta=object_meta
            ),
        }

    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            if options.allow_any_items and args[0] is Any:
                return {"type": "array"}
            return {
                "type": "array",
                "items": _annotation_to_json_schema(
                    args[0], seen=seen, options=options, object_meta=object_meta
                ),
            }
        raise TypeError(
            f"Unsupported tuple annotation {tp!r}: "
            "only variable-length tuples like tuple[str, ...] are supported."
        )

    if options.allow_mapping and origin in (dict, Mapping):
        if len(args) != 2:
            raise TypeError(
                f"Unsupported mapping annotation {tp!r}: "
                "specify key and value types such as dict[str, str]."
            )
        key_type, _ = _extract_annotated(
            args[0], collect_descriptions=options.collect_descriptions
        )
        if key_type is not str:
            raise TypeError(
                f"Unsupported mapping key type {args[0]!r} in {tp!r}: "
                "JSON object keys must be str."
            )
        if options.allow_any_items and args[1] is Any:
            return {"type": "object"}
        return {
            "type": "object",
            "additionalProperties": _annotation_to_json_schema(
                args[1], seen=seen, options=options, object_meta=object_meta
            ),
        }

    raise TypeError(
        f"Unsupported type annotation {tp!r} in {options.error_context}: "
        f"supported types are {options.supported_types_summary}"
    )


def _dataclass_to_json_schema(
    cls: type[Any],
    *,
    seen: frozenset[type[Any]],
    options: _SchemaCompilerOptions,
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a stdlib ``dataclass`` type into a JSON Schema object."""
    if cls in seen:
        raise ValueError(
            f"Recursive dataclass schema is not supported: {cls.__name__!r}"
        )
    next_seen = seen | {cls}
    meta = object_meta.get(cls) if object_meta is not None else None
    if meta is None:
        meta = (
            _get_cached_object_meta(cls)
            if options.cache_object_meta
            else _resolve_object_meta(cls)
        )
        if object_meta is not None:
            object_meta[cls] = meta
    hints = meta.hints
    properties: dict[str, Any] = {}
    required: list[str] = []

    for dc_field in meta.init_fields:
        if dc_field.name not in hints:
            raise TypeError(
                f"Dataclass {cls.__name__!r} field {dc_field.name!r} "
                "is missing a type annotation."
            )
        field_schema = _annotation_to_json_schema(
            hints[dc_field.name],
            seen=next_seen,
            options=options,
            object_meta=object_meta,
        )
        if options.strict or not dc_field.has_default:
            required.append(dc_field.name)
        if options.emit_defaults and dc_field.default is not dataclasses.MISSING:
            ok, default_val = _json_serializable_default(dc_field.default)
            if ok:
                field_schema["default"] = default_val
        properties[dc_field.name] = field_schema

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
    seen: frozenset[type[Any]],
    options: _SchemaCompilerOptions,
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a ``TypedDict`` class into a JSON Schema object."""
    if cls in seen:
        raise ValueError(
            f"Recursive TypedDict schema is not supported: {cls.__name__!r}"
        )
    next_seen = seen | {cls}
    meta = object_meta.get(cls) if object_meta is not None else None
    if meta is None:
        meta = (
            _get_cached_object_meta(cls)
            if options.cache_object_meta
            else _resolve_object_meta(cls)
        )
        if object_meta is not None:
            object_meta[cls] = meta
    hints = meta.hints
    required_keys = meta.required_keys
    properties: dict[str, Any] = {}
    required: list[str] = []

    for key, annotation in hints.items():
        properties[key] = _annotation_to_json_schema(
            annotation, seen=next_seen, options=options, object_meta=object_meta
        )
        if options.strict or key in required_keys:
            required.append(key)

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }
