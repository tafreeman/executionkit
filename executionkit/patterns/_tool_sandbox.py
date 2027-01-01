"""Private ADR-015 bounded tool execution, policies, and timeout isolation."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import TYPE_CHECKING, Any, Protocol

from executionkit.approval import ApprovalGate, ApprovalRequest
from executionkit.engine.parallel import gather_resilient
from executionkit.observability import TraceCallback, TraceEvent, emit_trace
from executionkit.patterns._tool_dispatch import (
    _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    build_trace_arguments,
    format_approval_blocked_observation,
    format_call_cap_rejection,
    format_tool_argument_error,
    format_tool_failure_error,
    format_tool_timeout_error,
    format_unknown_tool_error,
    partition_round_tool_calls,
    validate_tool_arguments,
)
from executionkit.types import _UNSET_DEPS, RunContext, ToolResultEvent

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from executionkit.types import Tool

_DEFAULT_MAX_OBSERVATION_CHARS: int = 12_000
_TRUNCATION_MARKER: str = "\n[truncated]"


class _SingleToolExecutor(Protocol):
    """Protocol for an async single-tool execution callable."""

    async def __call__(
        self,
        *,
        tc_name: str,
        tc_arguments: dict[str, Any],
        tool_lookup: dict[str, Tool],
        tool_timeout: float | None,
        max_observation_chars: int,
        tc_id: str = "",
        round_num: int = 1,
        deps: Any = _UNSET_DEPS,
    ) -> str: ...


@dataclasses.dataclass(frozen=True, slots=True)
class ToolSandboxPolicy:
    """Bounded ADR-015 execution parameters for a single ReAct tool round."""

    tool_timeout: float | None = None
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND
    redact_trace_args: bool = True


def _truncate(text: str, max_chars: int) -> str:
    """Truncate text to at most ``max_chars`` chars, appending a marker if trimmed.

    When the limit is smaller than the truncation marker itself, return the
    leading slice of the original text instead of a partial marker.
    """
    if len(text) <= max_chars:
        return text
    if max_chars <= len(_TRUNCATION_MARKER):
        return text[:max_chars]
    keep = max_chars - len(_TRUNCATION_MARKER)
    return text[:keep] + _TRUNCATION_MARKER


async def execute_sandboxed_tool_call(
    *,
    tc_name: str,
    tc_arguments: dict[str, Any],
    tool_lookup: Mapping[str, Tool],
    tool_timeout: float | None,
    max_observation_chars: int,
    validate_args: Callable[[Mapping[str, Any], dict[str, Any]], str | None] = (
        validate_tool_arguments
    ),
    logger_name: str = __name__,
    tc_id: str = "",
    round_num: int = 1,
    deps: Any = _UNSET_DEPS,
) -> str:
    """Execute a single tool call within ADR-015 bounds and return the observation.

    Handles unknown tools, schema validation failures, timeouts, and exceptions
    gracefully by returning a bounded error description rather than propagating.
    When the target tool declares a :class:`~executionkit.types.RunContext`
    parameter and *deps* was supplied, a fresh ``RunContext`` is constructed
    for this call and injected alongside the validated model arguments without
    mutating *tc_arguments*.
    """
    tool = tool_lookup.get(tc_name)
    if tool is None:
        return format_unknown_tool_error(tc_name)

    error = validate_args(tool.parameters, tc_arguments)
    if error is not None:
        return format_tool_argument_error(tc_name, error)

    if tool.context_param is not None and deps is not _UNSET_DEPS:
        run_ctx = RunContext(
            deps=deps,
            round_num=round_num,
            tool_call_id=tc_id,
            tool_name=tc_name,
        )
        call_kwargs: dict[str, Any] = {**tc_arguments, tool.context_param: run_ctx}
    else:
        call_kwargs = tc_arguments

    timeout = tool_timeout if tool_timeout is not None else tool.timeout
    try:
        raw_result = await asyncio.wait_for(
            tool.execute(**call_kwargs),
            timeout=timeout,
        )
        return _truncate(str(raw_result), max_observation_chars)
    except TimeoutError:
        return format_tool_timeout_error(timeout)
    except Exception as exc:
        # exc_info=False: tracebacks can carry tool arguments, URLs, or
        # credentials; the exception type in the message is sufficient signal.
        logging.getLogger(logger_name).debug(
            "Tool '%s' raised %s", tc_name, type(exc).__name__, exc_info=False
        )
        return format_tool_failure_error(tc_name, exc)


async def execute_tool_calls_round(
    tool_calls: Any,
    tool_lookup: dict[str, Tool],
    policy: ToolSandboxPolicy,
    metadata: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    execute_call: _SingleToolExecutor | None = None,
    round_num: int = 1,
    deps: Any = _UNSET_DEPS,
) -> list[ToolResultEvent]:
    """Execute one round's tool calls concurrently within ADR-015 bounds.

    Applies per-round call caps, trace redaction, optional approval-gate checks,
    and resilient concurrent execution while preserving deterministic transcript
    ordering.  Returns ordered :class:`~executionkit.types.ToolResultEvent`
    instances for every executed, blocked, or rejected tool call.
    """
    run_call = execute_call or execute_sandboxed_tool_call

    async def _run_one(tc: Any) -> tuple[Any, str, bool]:
        trace_args = build_trace_arguments(
            tc.arguments, redact_trace_args=policy.redact_trace_args
        )
        await emit_trace(
            trace,
            TraceEvent.create(
                "tool_call_start",
                {
                    "tool_name": tc.name,
                    "tool_call_id": tc.id,
                    "arguments": trace_args,
                },
            ),
        )
        decision = (
            await approval_gate.request(
                ApprovalRequest.create(
                    "tool_call",
                    tc.name,
                    {"tool_call_id": tc.id, "arguments": tc.arguments},
                )
            )
            if approval_gate is not None
            else None
        )
        blocked = decision is not None and not decision.approved
        if blocked:
            observation = format_approval_blocked_observation(
                tc.name, decision.reason if decision is not None else ""
            )
        else:
            observation = await run_call(
                tc_name=tc.name,
                tc_arguments=tc.arguments,
                tool_lookup=tool_lookup,
                tool_timeout=policy.tool_timeout,
                max_observation_chars=policy.max_observation_chars,
                tc_id=tc.id,
                round_num=round_num,
                deps=deps,
            )
        await emit_trace(
            trace,
            TraceEvent.create(
                "tool_call_end",
                {
                    "tool_name": tc.name,
                    "tool_call_id": tc.id,
                    "blocked": blocked,
                },
            ),
        )
        return tc, observation, blocked

    all_calls, calls, rejected_calls = partition_round_tool_calls(
        tool_calls, policy.max_tool_calls_per_round
    )
    # gather_resilient (return_exceptions=True): an UNEXPECTED raise inside a single
    # _run_one (e.g. an approval-gate or trace error) surfaces as a per-tool failure
    # rather than cancelling every sibling tool in the round. _run_one already maps
    # tool-execution errors to observation strings, so this only catches the
    # unexpected. Order is preserved, so results[i] pairs with calls[i].
    results = await gather_resilient([_run_one(tc) for tc in calls])
    result_events: list[ToolResultEvent] = []

    for tc, result in zip(calls, results, strict=True):
        if isinstance(result, BaseException):
            # Control-flow exceptions (CancelledError, KeyboardInterrupt,
            # SystemExit) are BaseException but not Exception — they must
            # propagate, never become a tool observation.
            if not isinstance(result, Exception):
                raise result
            observation = format_tool_failure_error(tc.name, result)
            blocked = False
        else:
            _, observation, blocked = result
        metadata["tool_calls_made"] = int(metadata["tool_calls_made"]) + 1
        if observation.endswith(_TRUNCATION_MARKER):
            metadata["truncated_observations"] = (
                int(metadata["truncated_observations"]) + 1
            )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": observation,
            }
        )
        result_events.append(
            ToolResultEvent(
                tool_call_id=tc.id,
                tool_name=tc.name,
                content=observation,
                round=round_num,
                blocked=blocked,
                rejected=False,
            )
        )

    # Rejected surplus calls were never executed (no start/end trace events);
    # each still gets a tool-role answer so the transcript stays well-formed.
    for tc in rejected_calls:
        metadata["rejected_tool_calls"] = int(metadata["rejected_tool_calls"]) + 1
        rejection = format_call_cap_rejection(
            len(all_calls), policy.max_tool_calls_per_round
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": tc.id,
                "content": rejection,
            }
        )
        result_events.append(
            ToolResultEvent(
                tool_call_id=tc.id,
                tool_name=tc.name,
                content=rejection,
                round=round_num,
                blocked=False,
                rejected=True,
            )
        )

    return result_events
