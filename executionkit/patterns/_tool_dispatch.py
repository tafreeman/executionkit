"""Private tool registration, argument validation, call caps, and error formatting."""

from __future__ import annotations

import importlib.util
import logging
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from executionkit.types import Tool

# Per-round ceiling on model-requested tool calls. Everything in a round runs
# concurrently, so an unbounded round is an unbounded concurrent fan-out — a
# buggy or adversarial model requesting hundreds of calls must hit a wall.
# Generous relative to real models (typically < 10 parallel calls per turn).
_DEFAULT_MAX_TOOL_CALLS_PER_ROUND: int = 32

_JSON_SCHEMA_TYPE_MAP: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}

_JSONSCHEMA_MODULE: str = "jsonschema"

_TIER_A_UNEXPRESSIBLE: tuple[str, ...] = (
    "enum",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "pattern",
    "anyOf",
    "oneOf",
    "allOf",
)


def _check_required_args(required: list[str], arguments: dict[str, Any]) -> str | None:
    """Return an error string if any required argument is missing, else None."""
    for key in required:
        if key not in arguments:
            return f"Missing required argument: '{key}'"
    return None


def _check_additional_args(
    props: dict[str, Any],
    additional: bool | dict[str, Any],
    arguments: dict[str, Any],
) -> str | None:
    """Return an error string if additionalProperties is False and an extra key
    is present, else None."""
    if additional is not False:
        return None
    for key in arguments:
        if key not in props:
            return f"Unexpected argument: '{key}' (additionalProperties is false)"
    return None


def _matches_json_type(value: Any, type_name: str) -> bool:
    """Return True if *value* satisfies one JSON Schema type name."""
    if type_name == "null":
        return value is None
    # bool is a subclass of int in Python, so isinstance(True, int) is True.
    # Reject booleans explicitly when an integer or number is expected.
    if type_name in ("integer", "number") and isinstance(value, bool):
        return False
    return isinstance(value, _JSON_SCHEMA_TYPE_MAP[type_name])


def _check_arg_type(key: str, value: Any, prop_schema: Any) -> str | None:
    """Return an error string if *value* does not match the JSON Schema type for
    *key*, else None.  Returns None immediately when no mapped type is declared.

    ``type`` may be a string or a list of strings (e.g. ``["string", "null"]``);
    a list matches when any listed type matches.  Unknown names are skipped.
    A non-mapping subschema (a bare boolean) or a ``type`` that is neither a
    string nor a list is skipped; the Tier B / fail-closed path owns those.
    """
    if not isinstance(prop_schema, Mapping):
        return None
    declared: Any = prop_schema.get("type")
    if isinstance(declared, list):
        known = [
            t
            for t in declared
            if isinstance(t, str) and (t == "null" or t in _JSON_SCHEMA_TYPE_MAP)
        ]
        if not known or any(_matches_json_type(value, t) for t in known):
            return None
        return (
            f"Argument '{key}' expected type {' or '.join(repr(t) for t in known)}, "
            f"got {type(value).__name__}"
        )
    if not isinstance(declared, str):
        return None
    expected_type: str = declared
    if not expected_type or expected_type not in _JSON_SCHEMA_TYPE_MAP:
        return None
    if expected_type in ("integer", "number") and isinstance(value, bool):
        return f"Argument '{key}' expected type '{expected_type}', got bool"
    if not isinstance(value, _JSON_SCHEMA_TYPE_MAP[expected_type]):
        return (
            f"Argument '{key}' expected type '{expected_type}', "
            f"got {type(value).__name__}"
        )
    return None


def _jsonschema_available() -> bool:
    """Return True if the optional ``jsonschema`` package can be imported.

    Detected via :func:`importlib.util.find_spec` at call time (deliberately not
    cached) so the result tracks the current environment and stays patchable in
    tests.  The lookup cost is negligible next to the LLM round-trip preceding
    each tool call.
    """
    return importlib.util.find_spec(_JSONSCHEMA_MODULE) is not None


def _subset_validate_tool_args(
    parameters_schema: Mapping[str, Any], arguments: dict[str, Any]
) -> str | None:
    """Tier A: dependency-free subset validator.

    Checks required fields, ``additionalProperties: false``, and top-level
    property types.  Returns None if valid, or an error string otherwise.
    """
    props: dict[str, Any] = parameters_schema.get("properties", {})
    required: list[str] = parameters_schema.get("required", [])
    additional: bool | dict[str, Any] = parameters_schema.get(
        "additionalProperties", True
    )

    error = _check_required_args(required, arguments)
    if error is not None:
        return error

    error = _check_additional_args(props, additional, arguments)
    if error is not None:
        return error

    for key, value in arguments.items():
        if key not in props:
            continue
        error = _check_arg_type(key, value, props[key])
        if error is not None:
            return error

    return None


def _jsonschema_validate_tool_args(
    parameters_schema: Mapping[str, Any],
    arguments: dict[str, Any],
    *,
    logger_name: str = __name__,
) -> str | None:
    """Tier B: full JSON Schema validation via the optional ``jsonschema`` package.

    Covers what Tier A cannot express: nested objects, ``enum``,
    ``minimum``/``maximum``, ``minLength``/``maxLength``, ``pattern``, and
    ``anyOf``/``oneOf``.  A ``ValidationError`` (bad *arguments*) becomes an error
    string; a ``SchemaError`` (a malformed *tool schema*) is logged and treated as
    "no additional error" so a buggy schema cannot crash the loop.
    """
    import jsonschema  # local import: only reached when the extra is installed

    # ToolCall wraps its arguments in a MappingProxyType, which jsonschema does
    # not recognise as a JSON "object" (it type-checks against ``dict``).  Pass a
    # plain dict so a real tool call is not spuriously rejected; nested values are
    # already plain dicts (JSON-parsed), so a shallow copy is sufficient.
    try:
        jsonschema.validate(instance=dict(arguments), schema=dict(parameters_schema))
    except jsonschema.ValidationError as exc:
        return str(exc.message)
    except jsonschema.SchemaError as exc:
        logging.getLogger(logger_name).warning(
            "Invalid tool parameter schema; skipping jsonschema validation: %s",
            exc.message,
        )
    return None


def _schema_needs_tier_b(schema: Any, *, is_top_level: bool = True) -> bool:
    """Return True if *schema* (recursively) uses a constraint Tier A cannot check.

    Tier A's ``_subset_validate_tool_args`` is a flat, single-level validator:
    it only checks required fields, ``additionalProperties: false``, and
    property types at the TOP level of the schema — it never descends into
    nested ``object`` properties, and ``_check_arg_type`` never inspects
    ``items`` at all (it only confirms the property itself is a ``list``). So
    any ``required``/``additionalProperties``/``properties`` below the top
    level, or ANY ``items`` constraint at any level (even a plain scalar
    type), is silently unchecked by Tier A — on top of the top-level-only
    ``enum``/bounds/``pattern``/combinator gap. This walks the schema looking
    for any of those constraints so the caller can fail closed instead of
    silently accepting arguments Tier A rubber-stamps.

    JSON Schema (draft 6+) also permits a bare boolean as a (sub)schema:
    ``True`` accepts anything (trivially satisfied, no Tier B needed) and
    ``False`` rejects everything (which Tier A cannot enforce, so Tier B is
    needed). A malformed, non-Mapping/non-bool schema is treated the same as
    ``False`` — fail closed rather than crash.
    """
    if not isinstance(schema, Mapping):
        return schema is not True
    nested_only_keys = ("properties", "required", "additionalProperties")
    if any(key in schema for key in _TIER_A_UNEXPRESSIBLE):
        return True
    if not is_top_level and any(key in schema for key in nested_only_keys):
        return True
    if "items" in schema:
        return True
    properties = schema.get("properties")
    return (
        (schema.get("type") == "object" or "properties" in schema)
        and isinstance(properties, Mapping)
        and any(
            _schema_needs_tier_b(prop_schema, is_top_level=False)
            for prop_schema in properties.values()
        )
    )


def validate_tool_arguments(
    parameters_schema: Mapping[str, Any],
    arguments: dict[str, Any],
    *,
    jsonschema_available: Callable[[], bool] = _jsonschema_available,
    warn_once: Callable[[], None] | None = None,
    logger_name: str = __name__,
) -> str | None:
    """Validate tool-call *arguments* against the tool's JSON Schema.

    Two tiers run in order:

    * **Tier A** (always available): the dependency-free subset validator.
    * **Tier B** (when ``jsonschema`` is installed): full JSON Schema validation
      for the constraints Tier A cannot express.

    When ``jsonschema`` is not installed and the schema uses a constraint Tier A
    cannot express (see :data:`_TIER_A_UNEXPRESSIBLE`), this fails closed with
    an actionable error rather than silently accepting arguments that were
    never actually checked against that constraint.

    Returns None if the arguments are valid, otherwise an error string suitable
    for surfacing to the model as a tool observation.
    """
    error = _subset_validate_tool_args(parameters_schema, arguments)
    if error is not None:
        return error
    if jsonschema_available():
        return _jsonschema_validate_tool_args(
            parameters_schema, arguments, logger_name=logger_name
        )
    if warn_once is not None:
        warn_once()
    if _schema_needs_tier_b(parameters_schema):
        return (
            "Tool schema uses a constraint the built-in validator cannot check "
            "(e.g. enum/minimum/maximum/pattern) and the optional 'jsonschema' "
            "package is not installed; install it with "
            "'pip install executionkit[jsonschema]' to validate this schema"
        )
    return None


def _build_tool_lookup(tools: Sequence[Tool]) -> dict[str, Tool]:
    """Return a name -> :class:`Tool` registry, rejecting duplicate names.

    Tool calls are resolved by name alone, so two tools sharing a name would
    send *both* schemas to the model while only the last one registered could
    ever execute.  The collision is ambiguous rather than recoverable, so it is
    rejected before any provider call instead of silently shadowing a tool.

    Args:
        tools: Tool definitions supplied by the caller.

    Returns:
        A registry mapping each tool name to its :class:`Tool`.

    Raises:
        ValueError: If two or more tools share a name.
    """
    lookup: dict[str, Tool] = {}
    duplicates: list[str] = []
    for tool in tools:
        if tool.name in lookup and tool.name not in duplicates:
            duplicates.append(tool.name)
        lookup[tool.name] = tool
    if duplicates:
        names = ", ".join(repr(name) for name in duplicates)
        raise ValueError(f"react_loop() tool names must be unique, duplicated: {names}")
    return lookup


def partition_round_tool_calls(
    tool_calls: Iterable[Any], max_tool_calls_per_round: int
) -> tuple[list[Any], list[Any], list[Any]]:
    """Materialize *tool_calls* and split into ``(all, permitted, rejected)``."""
    all_calls = list(tool_calls)
    return (
        all_calls,
        all_calls[:max_tool_calls_per_round],
        all_calls[max_tool_calls_per_round:],
    )


def build_trace_arguments(
    arguments: Mapping[str, Any], *, redact_trace_args: bool
) -> dict[str, Any]:
    """Build ``tool_call_start`` trace arguments, redacting values by default."""
    if redact_trace_args:
        return dict.fromkeys(arguments, "[redacted]")
    return dict(arguments)


def format_unknown_tool_error(tc_name: str) -> str:
    """Format an observation for an unregistered tool name."""
    return f"Error: Unknown tool '{tc_name}'"


def format_tool_argument_error(tc_name: str, error: str) -> str:
    """Format an observation for a tool schema validation error."""
    return f"Tool '{tc_name}' argument error: {error}"


def format_tool_timeout_error(timeout: float | None) -> str:
    """Format an observation for a timed-out tool execution."""
    return f"Tool execution timed out after {timeout}s"


def format_tool_failure_error(tc_name: str, exc: BaseException) -> str:
    """Format an observation for an unexpected exception during tool execution."""
    return f"Tool '{tc_name}' failed: {type(exc).__name__}"


def format_approval_blocked_observation(tc_name: str, reason: str | None) -> str:
    """Format an observation when an :class:`ApprovalGate` denies execution."""
    suffix = f": {reason}" if reason else ""
    return f"Tool '{tc_name}' blocked by approval{suffix}"


def format_call_cap_rejection(
    total_requested: int, max_tool_calls_per_round: int
) -> str:
    """Format a rejection observation for calls exceeding the per-round cap."""
    return (
        f"Tool call rejected: this round requested {total_requested} "
        f"tool calls, exceeding the limit of "
        f"{max_tool_calls_per_round}. Retry with fewer calls."
    )
