"""React-loop pattern: think-act-observe tool-calling loop."""

from __future__ import annotations

import logging
from collections.abc import Callable
from itertools import chain
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, NoReturn, TypeVar, overload

from executionkit._constants import DEFAULT_MAX_TOKENS
from executionkit.cost import CostTracker
from executionkit.engine.json_extraction import extract_json
from executionkit.engine.messages import (
    assistant_message,
    assistant_tool_calls_message,
    prompt_messages,
    system_message,
    user_message,
)
from executionkit.engine.partial_json import PartialJsonParser
from executionkit.errors import MaxIterationsError, PatternError
from executionkit.patterns._checkpoint import build_react_checkpoint_state
from executionkit.patterns._schema import normalize_validation_error, resolve_schema
from executionkit.patterns._tool_dispatch import (
    _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    _build_tool_lookup,
    _jsonschema_available,
    validate_tool_arguments,
)
from executionkit.patterns._tool_dispatch import (
    _schema_needs_tier_b as _schema_needs_tier_b,
)
from executionkit.patterns._tool_dispatch import (
    _subset_validate_tool_args as _subset_validate_tool_args,
)
from executionkit.patterns._tool_sandbox import (
    _DEFAULT_MAX_OBSERVATION_CHARS,
    ToolSandboxPolicy,
    execute_sandboxed_tool_call,
    execute_tool_calls_round,
)
from executionkit.patterns._tool_sandbox import _truncate as _truncate
from executionkit.patterns.base import (
    _note_truncation,
    add_usage_on_error,
    checked_complete,
    checked_stream,
    run_checkpoint,
)
from executionkit.protocols import (
    LLMResponse,
    StreamingProvider,
    ToolCallingProvider,
    _provider_supports_tools,
)
from executionkit.types import (
    _UNSET_DEPS,
    PatternResult,
    RoundCompleteEvent,
    StreamEvent,
    StreamingPatternResult,
    StructuredDeltaEvent,
    TerminationReason,
    TextDeltaEvent,
    TokenUsage,
    Tool,
    ToolCallEvent,
    ToolResultEvent,
    _close_stream,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Mapping, Sequence

    from executionkit.approval import ApprovalGate
    from executionkit.engine.retry import RetryConfig
    from executionkit.observability import TraceCallback
    from executionkit.patterns._schema import StructuredValidator, StructuredValue
    from executionkit.types import CheckpointCallback, UserPrompt

__all__ = ["react_loop", "stream_react_loop"]

_T = TypeVar("_T")

# ---------------------------------------------------------------------------
# Module-level defaults — named constants; no magic numbers.
# ---------------------------------------------------------------------------

_DEFAULT_MAX_ROUNDS: int = 8
_DEFAULT_TEMPERATURE: float = 0.3
_DEFAULT_MAX_OUTPUT_RETRIES: int = 3

# Prefix prepended to the summarizer output when injected as a system message.
_SUMMARY_PREFIX: str = "Summary of earlier conversation: "

# An async callback that condenses dropped history messages into a short string.
# Receives the ordered messages trimming removed; returns either the summary text,
# or a ``(summary_text, TokenUsage)`` pair so the tokens the summarizer itself
# spent are folded into the loop's cost accounting and counted against ``max_cost``.
# Returning a bare ``str`` is treated as zero reported usage. Not exported from the
# public API — wire it via the react_loop(summarizer=...) param.
HistorySummarizer = Callable[
    ["Sequence[dict[str, Any]]"],
    "Awaitable[str | tuple[str, TokenUsage]]",
]

# Logged at most once per process when Tier B (jsonschema) is unavailable.
_subset_validator_warned: bool = False


def _warn_subset_validator_once() -> None:
    """Emit a one-time debug notice that only the Tier-A subset validator is active."""
    global _subset_validator_warned
    if not _subset_validator_warned:
        logging.getLogger(__name__).debug(
            "jsonschema not installed; using subset validator"
        )
        _subset_validator_warned = True


def _validate_tool_args(
    parameters_schema: Mapping[str, Any], arguments: dict[str, Any]
) -> str | None:
    """Validate tool-call *arguments* against the tool's JSON Schema."""
    return validate_tool_arguments(
        parameters_schema,
        arguments,
        jsonschema_available=_jsonschema_available,
        warn_once=_warn_subset_validator_once,
        logger_name=__name__,
    )


def _pinned_prefix_len(messages: list[dict[str, Any]]) -> int:
    """Return the count of leading pinned messages.

    Pins any leading ``system`` messages alongside the first non-system message
    (typically the original user prompt) so trimming and summarization never
    drop system instructions or the initial task.
    """
    if not messages:
        return 0
    idx = 0
    while idx < len(messages) and messages[idx].get("role") == "system":
        idx += 1
    if idx < len(messages):
        idx += 1
    return idx


def _message_blocks(
    messages: list[dict[str, Any]], *, start_index: int = 1
) -> list[list[dict[str, Any]]]:
    """Group conversation history into trim-safe blocks.

    Assistant tool-call messages and their following tool results are kept in
    the same block so history trimming never splits a request/result pair.
    """
    blocks: list[list[dict[str, Any]]] = []
    message_index = start_index
    while message_index < len(messages):
        message = messages[message_index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            block = [message]
            message_index += 1
            while (
                message_index < len(messages)
                and messages[message_index].get("role") == "tool"
            ):
                block.append(messages[message_index])
                message_index += 1
            blocks.append(block)
            continue
        blocks.append([message])
        message_index += 1
    return blocks


def _trim_messages(
    messages: list[dict[str, Any]], max_messages: int
) -> list[dict[str, Any]]:
    """Keep the pinned prefix and the most recent tail within *max_messages*.

    Always preserves leading ``system`` messages alongside the first non-system
    message (the original user prompt), subject to the ``max_messages`` cap.
    Returns a new list when trimming occurs; does not mutate the input.

    Args:
        messages: The full conversation history.
        max_messages: Maximum number of messages to keep. Must be >= 1.
            A value of 1 returns only the first message.

    Raises:
        ValueError: If ``max_messages`` is less than 1.
    """
    if max_messages < 1:
        raise ValueError(f"max_messages must be >= 1, got {max_messages}")
    if not messages:
        return []
    if len(messages) <= max_messages:
        return messages

    pinned_len = _pinned_prefix_len(messages)
    if max_messages <= pinned_len:
        return messages[:max_messages]

    remaining = max_messages - pinned_len
    selected_blocks: list[list[dict[str, Any]]] = []
    used = 0
    for block in reversed(_message_blocks(messages, start_index=pinned_len)):
        block_len = len(block)
        if used + block_len > remaining:
            break
        selected_blocks.append(block)
        used += block_len

    tail = list(chain.from_iterable(reversed(selected_blocks)))
    return [*messages[:pinned_len], *tail]


def _split_summary_result(
    result: str | tuple[str, TokenUsage],
) -> tuple[str, TokenUsage]:
    """Normalise a summarizer return into ``(summary_text, reported_usage)``.

    A summarizer may return a bare string (no usage reported, counted as zero)
    or a ``(text, TokenUsage)`` pair so the tokens it spent are accounted.
    """
    if isinstance(result, tuple):
        return result[0], result[1]
    return result, TokenUsage()


async def _summarize_trimmed_window(
    history: list[dict[str, Any]],
    active_messages: list[dict[str, Any]],
    summarizer: HistorySummarizer,
    tracker: CostTracker,
    summary_cache: dict[int, str],
) -> list[dict[str, Any]]:
    """Return a new active window with a summary of the dropped messages injected.

    ``_trim_messages`` keeps ``history[0]`` plus a recent tail, so the dropped
    messages are the contiguous slice between the preserved first message and
    that tail. Because *history* only ever grows by appending, that slice is a
    stable prefix identified solely by its end boundary, so the boundary indexes
    *summary_cache*: a window whose boundary is unchanged across rounds reuses
    the cached summary and the *summarizer* is not called again.

    On a cache miss the dropped messages are passed (in order) to *summarizer*;
    any :class:`~executionkit.types.TokenUsage` it reports is folded into
    *tracker* so the next round's budget check counts it against ``max_cost``.
    The summary is inserted as a system message right after the first message.
    *history* and the caller's *active_messages* are not mutated — a fresh list
    is returned.
    """
    pinned_len = min(_pinned_prefix_len(history), len(active_messages))
    kept_tail_len = len(active_messages) - pinned_len
    boundary = len(history) - kept_tail_len
    summary_text = summary_cache.get(boundary)
    if summary_text is None:
        dropped = history[pinned_len:boundary]
        with add_usage_on_error(tracker):
            result = await summarizer(dropped)
        summary_text, reported_usage = _split_summary_result(result)
        tracker.add_usage(reported_usage)
        summary_cache[boundary] = summary_text
    return [
        *active_messages[:pinned_len],
        system_message(_SUMMARY_PREFIX + summary_text),
        *active_messages[pinned_len:],
    ]


def _validate_react_loop_bounds(
    max_rounds: int,
    max_observation_chars: int,
    tool_timeout: float | None,
    max_tokens: int | None,
    max_history_messages: int | None,
    max_tool_calls_per_round: int,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
) -> None:
    """Raise ValueError for invalid numeric react_loop bounds."""
    if max_rounds < 1:
        raise ValueError(f"max_rounds must be >= 1, got {max_rounds}")
    if max_tool_calls_per_round < 1:
        raise ValueError(
            f"max_tool_calls_per_round must be >= 1, got {max_tool_calls_per_round}"
        )
    if max_observation_chars < 1:
        raise ValueError(
            f"max_observation_chars must be >= 1, got {max_observation_chars}"
        )
    if tool_timeout is not None and tool_timeout <= 0:
        raise ValueError(f"tool_timeout must be > 0, got {tool_timeout}")
    if max_tokens is not None and max_tokens < 1:
        raise ValueError(f"max_tokens must be >= 1, got {max_tokens}")
    if max_history_messages is not None and max_history_messages < 1:
        raise ValueError(
            f"max_history_messages must be >= 1, got {max_history_messages}"
        )
    if max_output_retries < 0:
        raise ValueError(f"max_output_retries must be >= 0, got {max_output_retries}")


def _output_repair_message(error: str) -> str:
    """Build a concise user-role repair instruction carrying the exact error."""
    return (
        "Your previous response did not match the required output format.\n"
        f"Error: {error}\n\n"
        "Return a corrected valid JSON response matching the required schema."
    )


def _validate_react_loop_args(
    provider: ToolCallingProvider,
    max_rounds: int,
    max_observation_chars: int,
    tool_timeout: float | None,
    max_tokens: int | None,
    max_history_messages: int | None,
    max_tool_calls_per_round: int,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
) -> None:
    """Raise ValueError / TypeError for invalid react_loop arguments."""
    if not _provider_supports_tools(provider):
        raise TypeError(
            "react_loop() requires a ToolCallingProvider. "
            "Ensure the provider has supports_tools = True."
        )
    _validate_react_loop_bounds(
        max_rounds,
        max_observation_chars,
        tool_timeout,
        max_tokens,
        max_history_messages,
        max_tool_calls_per_round,
        max_output_retries,
    )


def _seed_messages(
    prompt: UserPrompt | None,
    messages: Sequence[dict[str, Any]] | None,
    system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    """Return the initial conversation list from *prompt* xor *messages*.

    Exactly one of *prompt* / *messages* must be supplied. The result is always
    a fresh ``list`` copy, so a caller's *messages* are never mutated by the loop.
    When *system_prompt* is non-empty, a leading ``system`` message is prepended
    unless *messages* already begins with the same system message.
    """
    if prompt is not None and messages is not None:
        raise ValueError("react_loop() accepts prompt or messages, not both")
    if messages is not None:
        if not messages:
            raise ValueError("react_loop() messages must be non-empty")
        seeded = list(messages)
        if system_prompt:
            first = seeded[0]
            if first.get("role") == "system" and first.get("content") == system_prompt:
                return seeded
            return [system_message(system_prompt), *seeded]
        return seeded
    if prompt is None:
        raise ValueError("react_loop() requires either prompt or messages")
    return prompt_messages(prompt, system_prompt)


def _validate_tool_deps(tools: Sequence[Tool], deps: Any) -> None:
    """Fail fast if any registered tool requires RunContext but deps was omitted."""
    if deps is not _UNSET_DEPS:
        return
    missing = [tool.name for tool in tools if tool.context_required]
    if missing:
        names = ", ".join(repr(name) for name in missing)
        noun = "Tool" if len(missing) == 1 else "Tools"
        verb = "requires" if len(missing) == 1 else "require"
        raise ValueError(
            f"{noun} {names} {verb} a RunContext, but no 'deps' argument was provided."
        )


def _init_react_loop_state(
    prompt: UserPrompt | None,
    messages: Sequence[dict[str, Any]] | None,
    tools: Sequence[Tool],
    deps: Any,
    *,
    system_prompt: str | None = None,
    **extra_metadata: Any,
) -> tuple[
    CostTracker,
    dict[str, Any],
    list[dict[str, Any]],
    dict[str, Tool],
    list[dict[str, Any]],
    dict[int, str],
]:
    """Initialize shared state, metadata, tools, and history for a ReAct loop."""
    metadata: dict[str, Any] = {
        "rounds": 0,
        "tool_calls_made": 0,
        "rejected_tool_calls": 0,
        "truncated_responses": 0,
        "truncated_observations": 0,
        "messages_trimmed": 0,
        "summarized": 0,
        "termination_reason": None,
        **extra_metadata,
    }
    tool_schemas = [tool.to_schema() for tool in tools]
    tool_lookup = _build_tool_lookup(tools)
    _validate_tool_deps(tools, deps)
    history = _seed_messages(prompt, messages, system_prompt)
    return CostTracker(), metadata, tool_schemas, tool_lookup, history, {}


async def _prepare_round_messages(
    history: list[dict[str, Any]],
    max_history_messages: int | None,
    summarizer: HistorySummarizer | None,
    tracker: CostTracker,
    summary_cache: dict[int, str],
    metadata: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return the active round window, trimming and summarizing when enabled."""
    if max_history_messages is None:
        return history
    active = _trim_messages(history, max_history_messages)
    if len(active) < len(history):
        metadata["messages_trimmed"] = int(metadata["messages_trimmed"]) + 1
        if summarizer is not None:
            active = await _summarize_trimmed_window(
                history, active, summarizer, tracker, summary_cache
            )
            metadata["summarized"] = int(metadata["summarized"]) + 1
    return active


async def _dispatch_round_checkpoint(
    on_checkpoint: CheckpointCallback | None,
    round_num: int,
    response: LLMResponse,
    tracker: CostTracker,
    history: list[dict[str, Any]],
    context: str,
) -> None:
    """Emit a checkpoint snapshot for a completed tool round when configured."""
    if on_checkpoint is None:
        return
    state = build_react_checkpoint_state(
        round_index=round_num - 1,
        last_response=response.content,
        tool_calls=response.tool_calls,
        tracker=tracker,
        messages=history,
    )
    await run_checkpoint(on_checkpoint, round_num - 1, state, context=context)


def _raise_max_rounds_exceeded(
    caller: str,
    metadata: dict[str, Any],
    history: list[dict[str, Any]],
    tracker: CostTracker,
) -> NoReturn:
    """Record MAX_ITERATIONS state and raise MaxIterationsError."""
    metadata["termination_reason"] = TerminationReason.MAX_ITERATIONS
    metadata["messages"] = tuple(history)
    raise MaxIterationsError(
        f"{caller} reached max_rounds without a final answer",
        cost=tracker.to_usage(),
        metadata=dict(metadata),
    )


def _build_assistant_message(response: Any) -> dict[str, Any]:
    """Build the assistant-role message dict from an LLM response with tool calls."""
    return assistant_tool_calls_message(response.content, response.tool_calls)


async def _execute_tool_call(
    *,
    tc_name: str,
    tc_arguments: dict[str, Any],
    tool_lookup: dict[str, Tool],
    tool_timeout: float | None,
    max_observation_chars: int,
    tc_id: str = "",
    round_num: int = 1,
    deps: Any = _UNSET_DEPS,
) -> str:
    """Execute a single tool call and return the (possibly truncated) result."""
    return await execute_sandboxed_tool_call(
        tc_name=tc_name,
        tc_arguments=tc_arguments,
        tool_lookup=tool_lookup,
        tool_timeout=tool_timeout,
        max_observation_chars=max_observation_chars,
        validate_args=_validate_tool_args,
        logger_name=__name__,
        tc_id=tc_id,
        round_num=round_num,
        deps=deps,
    )


async def _execute_tool_calls_round(
    tool_calls: Any,
    tool_lookup: dict[str, Tool],
    tool_timeout: float | None,
    max_observation_chars: int,
    metadata: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    round_num: int = 1,
    deps: Any = _UNSET_DEPS,
) -> list[ToolResultEvent]:
    """Execute one round's tool calls concurrently, appending observations."""
    policy = ToolSandboxPolicy(
        tool_timeout=tool_timeout,
        max_observation_chars=max_observation_chars,
        max_tool_calls_per_round=max_tool_calls_per_round,
        redact_trace_args=redact_trace_args,
    )
    return await execute_tool_calls_round(
        tool_calls,
        tool_lookup,
        policy,
        metadata,
        messages,
        trace=trace,
        approval_gate=approval_gate,
        execute_call=_execute_tool_call,
        round_num=round_num,
        deps=deps,
    )


@overload
async def react_loop(
    provider: ToolCallingProvider,
    prompt: UserPrompt | None = None,
    tools: Sequence[Tool] = (),
    *,
    messages: Sequence[dict[str, Any]] | None = None,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS,
    tool_timeout: float | None = None,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    max_history_messages: int | None = None,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    on_checkpoint: CheckpointCallback | None = None,
    summarizer: HistorySummarizer | None = None,
    schema: type[_T],
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[_T], str | None | bool] | None = None,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
    deps: Any = ...,
    system_prompt: str | None = None,
) -> PatternResult[_T]: ...


@overload
async def react_loop(
    provider: ToolCallingProvider,
    prompt: UserPrompt | None = None,
    tools: Sequence[Tool] = (),
    *,
    messages: Sequence[dict[str, Any]] | None = None,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS,
    tool_timeout: float | None = None,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    max_history_messages: int | None = None,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    on_checkpoint: CheckpointCallback | None = None,
    summarizer: HistorySummarizer | None = None,
    schema: Mapping[str, Any],
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: StructuredValidator | None = None,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
    deps: Any = ...,
    system_prompt: str | None = None,
) -> PatternResult[StructuredValue]: ...


@overload
async def react_loop(
    provider: ToolCallingProvider,
    prompt: UserPrompt | None = None,
    tools: Sequence[Tool] = (),
    *,
    messages: Sequence[dict[str, Any]] | None = None,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS,
    tool_timeout: float | None = None,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    max_history_messages: int | None = None,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    on_checkpoint: CheckpointCallback | None = None,
    summarizer: HistorySummarizer | None = None,
    schema: None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: StructuredValidator,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
    deps: Any = ...,
    system_prompt: str | None = None,
) -> PatternResult[StructuredValue]: ...


@overload
async def react_loop(
    provider: ToolCallingProvider,
    prompt: UserPrompt | None = None,
    tools: Sequence[Tool] = (),
    *,
    messages: Sequence[dict[str, Any]] | None = None,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS,
    tool_timeout: float | None = None,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    max_history_messages: int | None = None,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    on_checkpoint: CheckpointCallback | None = None,
    summarizer: HistorySummarizer | None = None,
    schema: None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: None = None,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
    deps: Any = ...,
    system_prompt: str | None = None,
) -> PatternResult[str]: ...


async def react_loop(
    provider: ToolCallingProvider,
    prompt: UserPrompt | None = None,
    tools: Sequence[Tool] = (),
    *,
    messages: Sequence[dict[str, Any]] | None = None,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS,
    tool_timeout: float | None = None,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_cost: TokenUsage | None = None,
    retry: RetryConfig | None = None,
    max_history_messages: int | None = None,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    on_checkpoint: CheckpointCallback | None = None,
    summarizer: HistorySummarizer | None = None,
    schema: type[Any] | Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[Any], str | None | bool] | None = None,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
    deps: Any = _UNSET_DEPS,
    system_prompt: str | None = None,
) -> PatternResult[Any]:
    """Execute a think-act-observe tool-calling loop.

    The LLM is called repeatedly with the conversation history and
    available tool schemas.  When the LLM returns tool calls, each tool
    is executed and its result appended as a tool-role message.  The loop
    ends when the LLM responds without tool calls (final answer) or
    ``max_rounds`` is exhausted.

    Supply **either** *prompt* (a single new user turn) **or** *messages* (a
    full prior conversation to continue), not both.  Passing *messages* enables
    multi-turn assistants: the returned ``metadata["messages"]`` holds the
    complete updated transcript (the input history plus this run's assistant
    turns, tool results, and final answer) ready to feed into the next call.

    Args:
        provider: LLM provider to call.
        prompt: Initial user prompt. Sugar for ``messages=[user_message(prompt)]``;
            mutually exclusive with *messages*.
        tools: Sequence of :class:`Tool` definitions available to the LLM.
            Names must be unique — tool calls are resolved by name, so a
            collision is rejected with ``ValueError`` before any provider call
            rather than shadowing the earlier tool.
        messages: A prior conversation (OpenAI-format message dicts) to continue
            instead of starting from *prompt*. The list is copied, never mutated.
        max_rounds: Maximum think-act-observe cycles.
        max_observation_chars: Truncation limit for each tool result.
        tool_timeout: Per-call timeout override.  Falls back to
            ``tool.timeout`` if ``None``.
        max_tool_calls_per_round: Ceiling on model-requested tool calls
            executed in a single round (they run concurrently, so this bounds
            the fan-out). Surplus calls are never executed; each receives a
            rejection observation telling the model to retry with fewer.
        temperature: Sampling temperature (lower = more deterministic).
        max_tokens: Maximum tokens per LLM completion.
        max_cost: Optional token/call budget.
        retry: Optional retry configuration per LLM call.
        max_history_messages: When set, trim the message history to at most
            this many entries before each LLM call. Always keeps the first
            message (the original prompt). ``None`` disables trimming.
        trace: Optional structured trace callback.
        approval_gate: Optional gate checked before each tool execution.
        redact_trace_args: When ``True`` (the default), argument *values* are
            replaced with ``"[redacted]"`` in ``tool_call_start`` trace events.
            Only argument *keys* are emitted, keeping traces useful for
            debugging without risking PII or credential leakage.  Set to
            ``False`` to include raw argument values (e.g. in controlled test
            environments).
        on_checkpoint: Optional callback invoked after each round that dispatched
            tool calls, receiving ``(round, state)`` where ``round`` is 0-based
            and ``state`` is a JSON-serializable dict with keys ``round``,
            ``last_response``, ``tool_calls_made`` (list of tool names),
            ``cost``, and ``messages`` (the full transcript so far, a list of
            message dicts). May be sync or async; exceptions are logged and
            swallowed so a failing checkpoint never aborts the loop.
        summarizer: Optional async callback used together with
            ``max_history_messages``. When trimming drops earlier messages, the
            dropped messages (in order) are passed to ``summarizer`` and the
            returned text is injected as a system message into the *per-round*
            window sent to the provider, immediately after the preserved first
            message. The stored transcript is never modified — only the active
            window. ``None`` (the default) disables summarization, leaving
            trimming behaviour unchanged.

            The callback may return either the summary text or a
            ``(text, TokenUsage)`` pair; reported usage is folded into the
            loop's cost accounting and counted against ``max_cost`` on the
            following round. Summaries are memoized by the dropped-window
            boundary, so a window that is unchanged across rounds is summarized
            at most once rather than re-summarized each round.
        schema: Optional output schema (a stdlib ``dataclass``, ``TypedDict``,
            duck-typed Pydantic v2 model class, or raw JSON Schema mapping).
            When supplied, ``react_loop()`` sends an OpenAI-compatible
            ``response_format`` payload alongside ``tools`` (unless disabled
            with ``response_format=False``), extracts JSON from the final
            non-tool response, validates and hydrates it, and runs in-loop
            repair on failures up to ``max_output_retries``.
        schema_name: Optional override for the ``json_schema.name`` sent in
            ``response_format``.
        strict: Whether to request OpenAI strict JSON Schema mode (default
            ``True``).
        response_format: Optional explicit ``response_format`` mapping override,
            or ``False`` to omit ``response_format`` from provider payloads
            (useful for endpoints that reject ``response_format`` alongside
            ``tools``) while still validating and hydrating the final response.
        validator: Optional post-parse validator returning ``None``, ``True``,
            or ``""`` on success, or ``False`` / an error string to trigger
            in-loop repair.
        max_output_retries: Maximum number of in-loop repair turns when output
            parsing or validation fails (default ``3``; ``0`` disables repair).
        deps: Optional runtime dependency object injected via a fresh
            :class:`~executionkit.types.RunContext` into any tool that declares
            a ``RunContext`` parameter. Omitting *deps* when a registered tool
            requires ``RunContext`` (no default value) raises :exc:`ValueError`
            before the first provider call. Never serialized into model schemas,
            traces, approval requests, or checkpoints.

    Returns:
        A :class:`PatternResult` whose ``value`` is the final LLM
        response (hydrated to the schema type when *schema* is supplied),
        ``score`` is ``None``, and ``metadata`` includes ``rounds`` and
        ``tool_calls_made``.

    Metadata:
        rounds (int): Number of think-act-observe cycles completed.
        tool_calls_made (int): Total individual tool invocations.
        rejected_tool_calls (int): Model-requested calls never executed because
            a round exceeded ``max_tool_calls_per_round``.
        truncated_responses (int): LLM responses truncated due to
            ``finish_reason=length``.
        truncated_observations (int): Tool results truncated due to
            ``max_observation_chars``.
        messages_trimmed (int): Number of rounds where history was trimmed.
        summarized (int): Number of rounds where trimming dropped messages and a
            ``summarizer`` was supplied, so an earlier-conversation summary was
            injected into that round's active window. Always 0 when no
            ``summarizer`` is provided.
        output_repair_attempts (int): Number of repair turns sent after final
            output JSON parsing or validation failed.
        schema_name (str | None): Resolved schema name, or ``None`` when no
            schema was supplied.
        response_format_sent (bool): Whether a ``response_format`` payload was
            included in provider requests.
        validated (bool): ``True`` when a schema or validator was active and
            accepted the final output; ``False`` otherwise.
        messages (tuple[dict, ...]): The full conversation transcript after the
            loop, including the seeded input, every assistant/tool turn, and the
            final assistant answer. Feed back in via ``messages=`` to continue.
        termination_reason (TerminationReason | None): How the loop ended.
            ``TerminationReason.NATURAL`` when the LLM returned a final
            answer; ``TerminationReason.MAX_ITERATIONS`` when ``max_rounds``
            was exhausted (also present on the raised
            :exc:`~executionkit.provider.MaxIterationsError`'s ``.metadata``).
            ``None`` only during error paths that abort early.
    """
    _validate_react_loop_args(
        provider,
        max_rounds,
        max_observation_chars,
        tool_timeout,
        max_tokens,
        max_history_messages,
        max_tool_calls_per_round,
        max_output_retries,
    )
    resolved = resolve_schema(
        schema,
        schema_name=schema_name,
        strict=strict,
        response_format=response_format,
    )
    output_active = schema is not None or validator is not None
    tracker, metadata, tool_schemas, tool_lookup, history, summary_cache = (
        _init_react_loop_state(
            prompt,
            messages,
            tools,
            deps,
            system_prompt=system_prompt,
            output_repair_attempts=0,
            schema_name=resolved.schema_name,
            response_format_sent=resolved.response_format is not None,
            validated=False,
        )
    )
    complete_kwargs: dict[str, Any] = {
        "temperature": temperature,
        "max_tokens": max_tokens,
        "tools": tool_schemas,
    }
    if resolved.response_format is not None:
        complete_kwargs["response_format"] = resolved.response_format

    for round_num in range(1, max_rounds + 1):
        active_messages = await _prepare_round_messages(
            history, max_history_messages, summarizer, tracker, summary_cache, metadata
        )
        response = await checked_complete(
            provider,
            active_messages,
            tracker,
            max_cost,
            retry,
            trace,
            **complete_kwargs,
        )
        _note_truncation(response, metadata, "react_loop")
        metadata["rounds"] = round_num

        if not response.has_tool_calls:
            if not output_active:
                metadata["termination_reason"] = TerminationReason.NATURAL
                history.append(assistant_message(response.content))
                return PatternResult[str](
                    value=response.content,
                    score=None,
                    cost=tracker.to_usage(),
                    metadata=MappingProxyType({**metadata, "messages": tuple(history)}),
                )

            hydrated_value: Any = None
            try:
                raw_value = extract_json(response.content)
            except ValueError as exc:
                validation_error: str | None = f"JSON parse failed: {exc}"
            else:
                with add_usage_on_error(tracker):
                    hydrated_value, schema_error = resolved.validate_and_hydrate(
                        raw_value
                    )
                    if schema_error is not None:
                        validation_error = schema_error
                    else:
                        validation_error = (
                            None
                            if validator is None
                            else normalize_validation_error(validator(hydrated_value))
                        )

            history.append(assistant_message(response.content))
            if validation_error is None:
                metadata["validated"] = True
                metadata["termination_reason"] = TerminationReason.NATURAL
                return PatternResult(
                    value=hydrated_value,
                    score=None,
                    cost=tracker.to_usage(),
                    metadata=MappingProxyType({**metadata, "messages": tuple(history)}),
                )

            repair_attempts = int(metadata["output_repair_attempts"])
            if repair_attempts >= max_output_retries:
                metadata["messages"] = tuple(history)
                raise PatternError(
                    validation_error,
                    cost=tracker.to_usage(),
                    metadata=dict(metadata),
                )

            if round_num == max_rounds:
                break

            metadata["output_repair_attempts"] = repair_attempts + 1
            history.append(user_message(_output_repair_message(validation_error)))
            continue

        history.append(_build_assistant_message(response))

        await _execute_tool_calls_round(
            response.tool_calls,
            tool_lookup,
            tool_timeout,
            max_observation_chars,
            metadata,
            history,
            max_tool_calls_per_round=max_tool_calls_per_round,
            trace=trace,
            approval_gate=approval_gate,
            redact_trace_args=redact_trace_args,
            round_num=round_num,
            deps=deps,
        )

        await _dispatch_round_checkpoint(
            on_checkpoint, round_num, response, tracker, history, "react_loop"
        )

    _raise_max_rounds_exceeded("react_loop()", metadata, history, tracker)


async def stream_react_loop(
    provider: StreamingProvider,
    prompt: UserPrompt | None = None,
    tools: Sequence[Tool] = (),
    *,
    messages: Sequence[dict[str, Any]] | None = None,
    max_rounds: int = _DEFAULT_MAX_ROUNDS,
    max_observation_chars: int = _DEFAULT_MAX_OBSERVATION_CHARS,
    tool_timeout: float | None = None,
    max_tool_calls_per_round: int = _DEFAULT_MAX_TOOL_CALLS_PER_ROUND,
    temperature: float | None = _DEFAULT_TEMPERATURE,
    max_tokens: int | None = DEFAULT_MAX_TOKENS,
    max_cost: TokenUsage | None = None,
    max_history_messages: int | None = None,
    trace: TraceCallback | None = None,
    approval_gate: ApprovalGate | None = None,
    redact_trace_args: bool = True,
    on_checkpoint: CheckpointCallback | None = None,
    summarizer: HistorySummarizer | None = None,
    schema: type[Any] | Mapping[str, Any] | None = None,
    schema_name: str | None = None,
    strict: bool = True,
    response_format: Mapping[str, Any] | Literal[False] | None = None,
    validator: Callable[[Any], str | None | bool] | None = None,
    max_output_retries: int = _DEFAULT_MAX_OUTPUT_RETRIES,
    deps: Any = _UNSET_DEPS,
    system_prompt: str | None = None,
) -> StreamingPatternResult:
    """Stream a multi-round think-act-observe tool-calling loop.

    Streams live text deltas on each model round via :func:`checked_stream`,
    reassembles completed tool calls once each round's SSE stream finishes,
    executes them using the same validation, sandboxing, approval gates,
    history trimming, summarization, and checkpointing as :func:`react_loop`,
    and yields typed :data:`~executionkit.types.StreamEvent` objects in order
    through ``result.event_stream``.

    When *schema* or *validator* is supplied, ``stream_react_loop()`` also
    streams deduplicated :class:`~executionkit.types.StructuredDeltaEvent`
    snapshots as tokens arrive, runs strict schema validation/hydration and
    *validator* on non-tool rounds before emitting the final event with
    ``is_final=True``, and runs in-loop repair up to *max_output_retries*.

    Backwards-compatible text-only callers may iterate ``result.text_stream``
    to receive live assistant text deltas across all rounds while tool rounds
    execute underneath, or iterate ``result.structured_stream`` for structured
    snapshots only. Single-consumer semantics are enforced across
    ``text_stream``, ``structured_stream``, and ``event_stream``.

    Mid-stream retries are intentionally unsupported (no ``retry`` parameter),
    because partial streams cannot be safely replayed.
    """
    if not isinstance(provider, StreamingProvider):
        raise TypeError(
            "stream_react_loop() requires a StreamingProvider. "
            f"{type(provider).__name__} does not implement stream()."
        )
    if tools and not _provider_supports_tools(provider):
        raise TypeError(
            "stream_react_loop() with tools requires a ToolCallingProvider. "
            "Ensure the provider has supports_tools = True."
        )
    _validate_react_loop_bounds(
        max_rounds,
        max_observation_chars,
        tool_timeout,
        max_tokens,
        max_history_messages,
        max_tool_calls_per_round,
        max_output_retries,
    )
    resolved = resolve_schema(
        schema,
        schema_name=schema_name,
        strict=strict,
        response_format=response_format,
    )
    output_active = schema is not None or validator is not None

    tracker, metadata, tool_schemas, tool_lookup, history, summary_cache = (
        _init_react_loop_state(
            prompt,
            messages,
            tools,
            deps,
            system_prompt=system_prompt,
            streaming=True,
            output_repair_attempts=0,
            schema_name=resolved.schema_name,
            response_format_sent=resolved.response_format is not None,
            validated=False,
        )
    )

    async def _event_stream() -> AsyncIterator[StreamEvent]:
        for round_num in range(1, max_rounds + 1):
            active_messages = await _prepare_round_messages(
                history,
                max_history_messages,
                summarizer,
                tracker,
                summary_cache,
                metadata,
            )

            round_responses: list[LLMResponse] = []
            stream_kwargs: dict[str, Any] = {
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            if tool_schemas:
                stream_kwargs["tools"] = tool_schemas
            if resolved.response_format is not None:
                stream_kwargs["response_format"] = resolved.response_format

            round_stream = await checked_stream(
                provider,
                active_messages,
                tracker,
                max_cost,
                None,
                trace,
                response_sink=round_responses,
                **stream_kwargs,
            )
            attempt = int(metadata["output_repair_attempts"]) + 1
            parser = PartialJsonParser() if output_active else None
            last_revision = 0
            chunks: list[str] = []
            try:
                async for chunk in round_stream.text_stream:
                    chunks.append(chunk)
                    yield TextDeltaEvent(delta=chunk, round=round_num)
                    if parser is not None:
                        snapshot = parser.feed(chunk)
                        if snapshot is not None:
                            revision = parser.revision
                            if revision != last_revision:
                                last_revision = revision
                                yield StructuredDeltaEvent(
                                    value=snapshot,
                                    is_final=False,
                                    attempt=attempt,
                                    round=round_num,
                                )
            finally:
                await _close_stream(round_stream.text_stream)

            streamed_text = "".join(chunks)
            response = (
                round_responses[-1]
                if round_responses
                else LLMResponse(content=streamed_text)
            )
            latest_text = response.content if response.content else streamed_text
            _note_truncation(response, metadata, "stream_react_loop")
            metadata["rounds"] = round_num

            if not response.has_tool_calls:
                if not output_active:
                    metadata["termination_reason"] = TerminationReason.NATURAL
                    history.append(assistant_message(latest_text))
                    metadata["messages"] = tuple(history)
                    yield RoundCompleteEvent(
                        round=round_num,
                        finish_reason=response.finish_reason,
                        has_tool_calls=False,
                        cost=tracker.to_usage(),
                        termination_reason=TerminationReason.NATURAL,
                    )
                    return

                hydrated_value: Any = None
                try:
                    raw_value = extract_json(latest_text)
                except ValueError as exc:
                    validation_error: str | None = f"JSON parse failed: {exc}"
                else:
                    with add_usage_on_error(tracker):
                        hydrated_value, schema_error = resolved.validate_and_hydrate(
                            raw_value
                        )
                        if schema_error is not None:
                            validation_error = schema_error
                        else:
                            validation_error = (
                                None
                                if validator is None
                                else normalize_validation_error(
                                    validator(hydrated_value)
                                )
                            )

                history.append(assistant_message(latest_text))
                if validation_error is None:
                    metadata["validated"] = True
                    metadata["termination_reason"] = TerminationReason.NATURAL
                    metadata["messages"] = tuple(history)
                    yield StructuredDeltaEvent(
                        value=hydrated_value,
                        is_final=True,
                        attempt=attempt,
                        round=round_num,
                    )
                    yield RoundCompleteEvent(
                        round=round_num,
                        finish_reason=response.finish_reason,
                        has_tool_calls=False,
                        cost=tracker.to_usage(),
                        termination_reason=TerminationReason.NATURAL,
                    )
                    return

                repair_attempts = int(metadata["output_repair_attempts"])
                if repair_attempts >= max_output_retries:
                    metadata["messages"] = tuple(history)
                    raise PatternError(
                        validation_error,
                        cost=tracker.to_usage(),
                        metadata=dict(metadata),
                    )

                if round_num == max_rounds:
                    break

                metadata["output_repair_attempts"] = repair_attempts + 1
                history.append(user_message(_output_repair_message(validation_error)))
                metadata["messages"] = tuple(history)
                yield RoundCompleteEvent(
                    round=round_num,
                    finish_reason=response.finish_reason,
                    has_tool_calls=False,
                    cost=tracker.to_usage(),
                    termination_reason=None,
                )
                continue

            history.append(_build_assistant_message(response))
            for tc in response.tool_calls:
                yield ToolCallEvent(tool_call=tc, round=round_num)

            tool_events = await _execute_tool_calls_round(
                response.tool_calls,
                tool_lookup,
                tool_timeout,
                max_observation_chars,
                metadata,
                history,
                max_tool_calls_per_round=max_tool_calls_per_round,
                trace=trace,
                approval_gate=approval_gate,
                redact_trace_args=redact_trace_args,
                round_num=round_num,
                deps=deps,
            )
            for tool_event in tool_events:
                yield tool_event

            await _dispatch_round_checkpoint(
                on_checkpoint,
                round_num,
                response,
                tracker,
                history,
                "stream_react_loop",
            )

            metadata["messages"] = tuple(history)
            yield RoundCompleteEvent(
                round=round_num,
                finish_reason=response.finish_reason,
                has_tool_calls=True,
                cost=tracker.to_usage(),
                termination_reason=None,
            )

        _raise_max_rounds_exceeded("stream_react_loop()", metadata, history, tracker)

    return StreamingPatternResult(
        event_stream=_event_stream(),
        metadata=MappingProxyType(metadata),
        _usage_source=tracker.to_usage,
    )
