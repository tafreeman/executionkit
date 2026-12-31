"""Private stdlib-only function-to-Tool schema generation and execution helpers.

Keeps ExecutionKit dependency-free (ADR-004): derives OpenAI-compatible JSON
Schema parameter objects, docstring summaries, and per-parameter descriptions
from Python 3.11+ type annotations and docstrings using only the standard
library.
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import inspect
import json
import re
import types
from collections.abc import Awaitable, Callable, Mapping, Sequence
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

_GOOGLE_SECTION_RE = re.compile(
    r"^(Args|Arguments|Parameters|Returns|Raises|Yields|"
    r"Examples|Notes|Attributes|References|See Also):\s*$",
    re.IGNORECASE,
)
_GOOGLE_PARAM_SECTIONS = frozenset({"args", "arguments", "parameters"})
_GOOGLE_PARAM_LINE_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)(?:\s*\([^)]*\))?\s*:\s*(.*)$"
)

_NUMPY_UNDERLINE_RE = re.compile(r"^-{3,}\s*$")
_NUMPY_PARAM_SECTIONS = frozenset({"parameters", "arguments"})
_NUMPY_PARAM_LINE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\s*:.*)?$")


# ---------------------------------------------------------------------------
# Type annotation -> JSON Schema
# ---------------------------------------------------------------------------


def _is_dataclass_type(obj: Any) -> TypeGuard[type[Any]]:
    """Return True if *obj* is a dataclass class (not an instance)."""
    return isinstance(obj, type) and dataclasses.is_dataclass(obj)


def _extract_annotated(tp: Any) -> tuple[Any, str | None]:
    """Unwrap ``Annotated``/``Required``/``NotRequired`` and collect string metadata."""
    descriptions: list[str] = []
    while True:
        origin = get_origin(tp)
        if origin is Annotated:
            args = get_args(tp)
            if not args:
                raise TypeError("Unsupported bare Annotated annotation")
            tp = args[0]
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
class _ObjectMeta:
    """Precomputed field hints and key sets for a dataclass or TypedDict."""

    hints: Mapping[str, Any]
    allowed_keys: frozenset[str]
    required_keys: frozenset[str] = frozenset()


def _resolve_class_hints(cls: type[Any]) -> dict[str, Any]:
    """Resolve type hints for a dataclass or TypedDict class."""
    try:
        return get_type_hints(cls, include_extras=True)
    except Exception as exc:
        raise TypeError(
            f"Could not resolve type annotations for {cls.__name__!r}: {exc}"
        ) from exc


def _resolve_object_meta(cls: type[Any]) -> _ObjectMeta:
    """Resolve and package hints and key sets for a dataclass or TypedDict."""
    hints = _resolve_class_hints(cls)
    required_keys = (
        _typeddict_required_keys(cls, hints) if is_typeddict(cls) else frozenset()
    )
    return _ObjectMeta(
        hints=types.MappingProxyType(hints),
        allowed_keys=frozenset(hints),
        required_keys=required_keys,
    )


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
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a Python type annotation into a JSON Schema dictionary."""
    base_tp, annotated_desc = _extract_annotated(tp)
    schema = _base_annotation_to_json_schema(
        base_tp, seen=seen, object_meta=object_meta
    )
    if annotated_desc is not None and "description" not in schema:
        schema = {**schema, "description": annotated_desc}
    return schema


def _base_annotation_to_json_schema(
    tp: Any,
    *,
    seen: frozenset[type[Any]],
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert an unwrapped Python type annotation into a JSON Schema dict."""
    if tp is Any or tp is object:
        raise TypeError(
            f"Unsupported type annotation {tp!r} in tool schema: "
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
        return _dataclass_to_json_schema(tp, seen=seen, object_meta=object_meta)

    if is_typeddict(tp):
        return _typeddict_to_json_schema(tp, seen=seen, object_meta=object_meta)

    origin = get_origin(tp)
    args = get_args(tp)

    if origin is Literal:
        return _enum_schema(args)

    if origin in (Union, types.UnionType):
        if not args:
            raise TypeError(f"Unsupported empty Union annotation: {tp!r}")
        variants = [
            _annotation_to_json_schema(arg, seen=seen, object_meta=object_meta)
            for arg in args
        ]
        return {"anyOf": variants}

    if origin in (list, Sequence):
        if len(args) != 1:
            raise TypeError(
                f"Unsupported container annotation {tp!r}: "
                "specify an element type such as list[str]."
            )
        if args[0] is Any:
            return {"type": "array"}
        return {
            "type": "array",
            "items": _annotation_to_json_schema(
                args[0], seen=seen, object_meta=object_meta
            ),
        }

    if origin is tuple:
        if len(args) == 2 and args[1] is Ellipsis:
            if args[0] is Any:
                return {"type": "array"}
            return {
                "type": "array",
                "items": _annotation_to_json_schema(
                    args[0], seen=seen, object_meta=object_meta
                ),
            }
        raise TypeError(
            f"Unsupported tuple annotation {tp!r}: "
            "only variable-length tuples like tuple[str, ...] are supported."
        )

    if origin in (dict, Mapping):
        if len(args) != 2:
            raise TypeError(
                f"Unsupported mapping annotation {tp!r}: "
                "specify key and value types such as dict[str, str]."
            )
        key_type, _ = _extract_annotated(args[0])
        if key_type is not str:
            raise TypeError(
                f"Unsupported mapping key type {args[0]!r} in {tp!r}: "
                "JSON object keys must be str."
            )
        if args[1] is Any:
            return {"type": "object"}
        return {
            "type": "object",
            "additionalProperties": _annotation_to_json_schema(
                args[1], seen=seen, object_meta=object_meta
            ),
        }

    raise TypeError(
        f"Unsupported type annotation {tp!r} in tool schema: "
        "supported types are str, int, float, bool, None, T | None, "
        "list[T], dict[str, T], Literal, Enum, Annotated, TypedDict, and dataclass."
    )


def _dataclass_to_json_schema(
    cls: type[Any],
    *,
    seen: frozenset[type[Any]],
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a stdlib ``dataclass`` type into a JSON Schema object."""
    if cls in seen:
        raise ValueError(
            f"Recursive dataclass schema is not supported: {cls.__name__!r}"
        )
    next_seen = seen | {cls}
    meta = object_meta.get(cls) if object_meta is not None else None
    hints: Mapping[str, Any]
    if meta is None:
        resolved_hints = _resolve_class_hints(cls)
        if object_meta is not None:
            meta = _ObjectMeta(
                hints=types.MappingProxyType(resolved_hints),
                allowed_keys=frozenset(resolved_hints),
            )
            object_meta[cls] = meta
            hints = meta.hints
        else:
            hints = resolved_hints
    else:
        hints = meta.hints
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
        field_schema = _annotation_to_json_schema(
            hints[dc_field.name], seen=next_seen, object_meta=object_meta
        )
        has_default = (
            dc_field.default is not dataclasses.MISSING
            or dc_field.default_factory is not dataclasses.MISSING
        )
        if not has_default:
            required.append(dc_field.name)
        elif dc_field.default is not dataclasses.MISSING:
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
    object_meta: dict[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert a ``TypedDict`` class into a JSON Schema object."""
    if cls in seen:
        raise ValueError(
            f"Recursive TypedDict schema is not supported: {cls.__name__!r}"
        )
    next_seen = seen | {cls}
    meta = object_meta.get(cls) if object_meta is not None else None
    hints: Mapping[str, Any]
    if meta is None:
        resolved_hints = _resolve_class_hints(cls)
        required_keys = _typeddict_required_keys(cls, resolved_hints)
        if object_meta is not None:
            meta = _ObjectMeta(
                hints=types.MappingProxyType(resolved_hints),
                allowed_keys=frozenset(resolved_hints),
                required_keys=required_keys,
            )
            object_meta[cls] = meta
            hints = meta.hints
        else:
            hints = resolved_hints
    else:
        hints = meta.hints
        required_keys = meta.required_keys
    properties: dict[str, Any] = {}
    required: list[str] = []

    for key, annotation in hints.items():
        properties[key] = _annotation_to_json_schema(
            annotation, seen=next_seen, object_meta=object_meta
        )
        if key in required_keys:
            required.append(key)

    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


# ---------------------------------------------------------------------------
# Docstring parsing (summary + Google-style / NumPy-style parameter docs)
# ---------------------------------------------------------------------------


def _is_numpy_section_header(lines: list[str], idx: int) -> bool:
    """Return True if ``lines[idx]`` is a NumPy-style section heading."""
    if idx + 1 >= len(lines):
        return False
    title = lines[idx].strip()
    underline = lines[idx + 1].strip()
    return (
        bool(title)
        and title.replace(" ", "").isalpha()
        and bool(_NUMPY_UNDERLINE_RE.match(underline))
    )


def _parse_google_params(lines: list[str], start: int) -> tuple[dict[str, str], int]:
    """Parse indented Google-style parameter entries starting at *start*."""
    params: dict[str, str] = {}
    current_name: str | None = None
    current_parts: list[str] = []
    base_indent: int | None = None
    idx = start

    def _flush() -> None:
        if current_name is not None:
            desc = " ".join(part for part in current_parts if part).strip()
            if desc:
                params[current_name] = desc

    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped:
            idx += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            break
        if base_indent is None:
            base_indent = indent
        if indent < base_indent:
            break
        if indent == base_indent:
            match = _GOOGLE_PARAM_LINE_RE.match(stripped)
            if match:
                _flush()
                current_name = match.group(1)
                first_part = match.group(2).strip()
                current_parts = [first_part] if first_part else []
            else:
                break
        elif current_name is not None:
            current_parts.append(stripped)
        idx += 1

    _flush()
    return params, idx


def _parse_numpy_params(lines: list[str], start: int) -> tuple[dict[str, str], int]:
    """Parse NumPy-style parameter entries starting at *start* (after underline)."""
    params: dict[str, str] = {}
    current_name: str | None = None
    current_parts: list[str] = []
    idx = start

    def _flush() -> None:
        if current_name is not None:
            desc = " ".join(part for part in current_parts if part).strip()
            if desc:
                params[current_name] = desc

    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped:
            idx += 1
            continue
        if _is_numpy_section_header(lines, idx) or _GOOGLE_SECTION_RE.match(stripped):
            break
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            match = _NUMPY_PARAM_LINE_RE.match(stripped)
            if match:
                _flush()
                current_name = match.group(1)
                current_parts = []
            else:
                break
        elif current_name is not None:
            current_parts.append(stripped)
        idx += 1

    _flush()
    return params, idx


def _parse_docstring(doc: str | None) -> tuple[str, dict[str, str]]:
    """Extract the summary line/paragraph and per-parameter descriptions."""
    if not doc:
        return "", {}
    cleaned = inspect.cleandoc(doc)
    lines = cleaned.splitlines()

    # Extract summary: first non-empty paragraph before any section header.
    summary_lines: list[str] = []
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped:
            break
        if _GOOGLE_SECTION_RE.match(stripped) or _is_numpy_section_header(lines, idx):
            break
        summary_lines.append(stripped)
        idx += 1
    summary = " ".join(summary_lines).strip()

    # Scan for Google-style or NumPy-style parameter sections.
    param_docs: dict[str, str] = {}
    scan = 0
    while scan < len(lines):
        stripped = lines[scan].strip()
        google_match = _GOOGLE_SECTION_RE.match(stripped)
        if google_match and google_match.group(1).lower() in _GOOGLE_PARAM_SECTIONS:
            parsed, scan = _parse_google_params(lines, scan + 1)
            param_docs.update(parsed)
            continue
        if (
            _is_numpy_section_header(lines, scan)
            and stripped.lower() in _NUMPY_PARAM_SECTIONS
        ):
            parsed, scan = _parse_numpy_params(lines, scan + 2)
            param_docs.update(parsed)
            continue
        scan += 1

    return summary, param_docs


# ---------------------------------------------------------------------------
# Argument conversion
# ---------------------------------------------------------------------------

_JSON_SCALARS: dict[Any, tuple[type[Any], ...]] = {
    str: (str,),
    bool: (bool,),
    int: (int,),
    float: (int, float),
    None: (types.NoneType,),
    types.NoneType: (types.NoneType,),
}


def _union_member_accepts(tp: Any, value: Any) -> bool:
    """Return True if a scalar or ``Literal`` union member admits *value*."""
    if get_origin(tp) is Literal:
        return any(value == arg and type(value) is type(arg) for arg in get_args(tp))
    if isinstance(value, bool) and tp is not bool:
        return False
    return isinstance(value, _JSON_SCALARS[tp])


def _convert_union(
    args: Sequence[Any],
    value: Any,
    *,
    object_meta: Mapping[type[Any], _ObjectMeta] | None = None,
) -> Any:
    """Convert *value* with the first union member that accepts it."""
    for arg in args:
        member, _ = _extract_annotated(arg)
        if member in _JSON_SCALARS or get_origin(member) is Literal:
            if _union_member_accepts(member, value):
                return value
            continue
        try:
            return _convert_argument(member, value, object_meta=object_meta)
        except (TypeError, ValueError):
            continue
    raise TypeError(f"Argument value {value!r} matches no member of the union.")


def _convert_object(
    tp: type[Any],
    value: Mapping[str, Any],
    *,
    meta: _ObjectMeta | None = None,
    object_meta: Mapping[type[Any], _ObjectMeta] | None = None,
) -> dict[str, Any]:
    """Convert the fields of a JSON object bound for a dataclass or TypedDict."""
    resolved = meta
    if resolved is None:
        resolved = (
            object_meta.get(tp) if object_meta is not None else None
        ) or _resolve_object_meta(tp)
    if not (value.keys() <= resolved.allowed_keys):
        unknown = sorted(value.keys() - resolved.allowed_keys)
        raise TypeError(f"Unexpected fields for {tp.__name__!r}: {unknown}")
    return {
        key: _convert_argument(resolved.hints[key], item, object_meta=object_meta)
        for key, item in value.items()
    }


def _convert_argument(
    tp: Any,
    value: Any,
    *,
    object_meta: Mapping[type[Any], _ObjectMeta] | None = None,
) -> Any:
    """Convert a decoded JSON *value* into the Python type *tp* declares.

    The model sends JSON, so an ``Enum`` parameter arrives as its value and a
    ``dataclass`` parameter as a dict. Scalars are returned unchanged because
    the loop has already validated them against the schema.
    """
    tp, _ = _extract_annotated(tp)
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return tp(value)
    if _is_dataclass_type(tp) or is_typeddict(tp):
        if not isinstance(value, Mapping):
            raise TypeError(f"Expected an object for {tp.__name__!r}, got {value!r}")
        meta = (
            object_meta.get(tp) if object_meta is not None else None
        ) or _resolve_object_meta(tp)
        fields = _convert_object(tp, value, meta=meta, object_meta=object_meta)
        if is_typeddict(tp):
            if meta.required_keys and not (meta.required_keys <= fields.keys()):
                missing = sorted(meta.required_keys - fields.keys())
                raise TypeError(f"Missing fields for {tp.__name__!r}: {missing}")
            return fields
        return tp(**fields)

    origin = get_origin(tp)
    args = get_args(tp)
    if origin in (Union, types.UnionType):
        return _convert_union(args, value, object_meta=object_meta)
    if origin in (list, Sequence, tuple):
        if not isinstance(value, list):
            raise TypeError(f"Expected an array for {tp!r}, got {value!r}")
        if args[0] is Any:
            items = list(value)
        else:
            items = [
                _convert_argument(args[0], item, object_meta=object_meta)
                for item in value
            ]
        return tuple(items) if origin is tuple else items
    if origin in (dict, Mapping):
        if not isinstance(value, Mapping):
            raise TypeError(f"Expected an object for {tp!r}, got {value!r}")
        if args[1] is Any:
            return dict(value)
        return {
            key: _convert_argument(args[1], item, object_meta=object_meta)
            for key, item in value.items()
        }
    return value


# ---------------------------------------------------------------------------
# Return coercion and async wrapper
# ---------------------------------------------------------------------------


def _json_default(obj: Any) -> Any:
    """Serialize dataclass instances inside nested containers for ``json.dumps``."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _coerce_tool_result(value: Any) -> str:
    """Convert a tool return value into a string observation."""
    if isinstance(value, str):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        try:
            return json.dumps(dataclasses.asdict(value), default=_json_default)
        except (TypeError, ValueError):
            return str(value)
    if value is None or isinstance(value, (bool, int, float, dict, list)):
        try:
            return json.dumps(value, default=_json_default)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _unwrap_callable_object(fn: Any) -> Any:
    """Return ``fn.__call__`` for callable instances, else *fn*."""
    if not inspect.isfunction(fn) and not inspect.ismethod(fn):
        return fn.__call__
    return fn


def _is_async_callable(fn: Callable[..., Any]) -> bool:
    """Return True if *fn* is a coroutine function or async callable object."""
    if inspect.iscoroutinefunction(fn):
        return True
    return inspect.iscoroutinefunction(_unwrap_callable_object(fn))


def _resolve_callable_hints(fn: Callable[..., Any], fn_name: str) -> dict[str, Any]:
    """Resolve parameter type hints for *fn*, handling callable instances too."""
    target = _unwrap_callable_object(fn)
    try:
        return get_type_hints(target, include_extras=True)
    except Exception as exc:
        raise TypeError(
            f"Could not resolve type annotations for {fn_name!r}: {exc}"
        ) from exc


def build_tool_spec(
    fn: Callable[..., Any],
    *,
    name: str | None = None,
    description: str | None = None,
) -> tuple[str, str, dict[str, Any], Callable[..., Awaitable[str]]]:
    """Inspect *fn* and return ``(name, description, parameters_schema, execute)``.

    Raises:
        TypeError: If *fn* is not callable, has unsupported signature kinds
            (``*args``, ``**kwargs``, positional-only), has missing/unresolvable
            type annotations, or uses an unsupported parameter type.
        ValueError: If the resolved tool name or description is empty, or if a
            parameter schema contains an invalid type definition (e.g., empty
            Enum or recursive dataclass/TypedDict).
    """
    if not callable(fn):
        raise TypeError(f"Expected a callable, got {type(fn).__name__}")

    raw_name = getattr(fn, "__name__", None)
    tool_name = name if name is not None else raw_name
    if (
        not isinstance(tool_name, str)
        or not tool_name.strip()
        or tool_name == "<lambda>"
    ):
        raise ValueError(
            "Tool name must be a non-empty string "
            "(pass name=... explicitly for anonymous or callable-object tools)."
        )
    tool_name = tool_name.strip()

    doc = inspect.getdoc(fn)
    if doc is None:
        doc = inspect.getdoc(_unwrap_callable_object(fn))
    doc_summary, param_docs = _parse_docstring(doc)

    tool_description = description if description is not None else doc_summary
    if not isinstance(tool_description, str) or not tool_description.strip():
        raise ValueError(
            f"Tool {tool_name!r} requires a non-empty description "
            "(add a docstring or pass description=...)."
        )
    tool_description = tool_description.strip()

    sig = inspect.signature(fn)
    hints = _resolve_callable_hints(fn, tool_name)

    properties: dict[str, Any] = {}
    required: list[str] = []
    object_meta: dict[type[Any], _ObjectMeta] = {}

    for param_name, param in sig.parameters.items():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            raise TypeError(
                f"Tool function {tool_name!r} cannot have *args "
                f"parameter {param_name!r}."
            )
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            raise TypeError(
                f"Tool function {tool_name!r} cannot have **kwargs "
                f"parameter {param_name!r}."
            )
        if param.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise TypeError(
                f"Tool function {tool_name!r} cannot have positional-only "
                f"parameter {param_name!r}."
            )
        if param_name not in hints:
            raise TypeError(
                f"Tool function {tool_name!r} parameter {param_name!r} "
                "is missing a type annotation."
            )

        prop_schema = _annotation_to_json_schema(
            hints[param_name], seen=frozenset(), object_meta=object_meta
        )

        # Annotated string metadata takes precedence over docstring parameter docs.
        if "description" not in prop_schema and param_name in param_docs:
            prop_schema["description"] = param_docs[param_name]

        if param.default is inspect.Parameter.empty:
            required.append(param_name)
        else:
            ok, default_val = _json_serializable_default(param.default)
            if ok:
                prop_schema["default"] = default_val

        properties[param_name] = prop_schema

    parameters_schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }

    frozen_object_meta: Mapping[type[Any], _ObjectMeta] = types.MappingProxyType(
        object_meta
    )
    is_async = _is_async_callable(fn)

    async def _execute(**kwargs: Any) -> str:
        kwargs = {
            key: _convert_argument(hints[key], value, object_meta=frozen_object_meta)
            if key in properties
            else value
            for key, value in kwargs.items()
        }
        if is_async:
            result = await fn(**kwargs)
        else:
            result = await asyncio.to_thread(fn, **kwargs)
        return _coerce_tool_result(result)

    return tool_name, tool_description, parameters_schema, _execute
