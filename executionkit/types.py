"""Core value types for ExecutionKit.

The dataclasses in this module are frozen and slotted. Freezing prevents field
reassignment; it does not make caller-supplied nested objects immutable.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Generic, TypeAlias, TypeVar, cast, overload

from executionkit._constants import DEFAULT_TOOL_TIMEOUT_SECONDS
from executionkit._tool_schema import build_tool_spec

if TYPE_CHECKING:
    from executionkit.protocols import LLMProvider, ToolCall

T = TypeVar("T")
DepsT = TypeVar("DepsT", covariant=True)

# Sentinel distinguishing an omitted ``deps`` argument from an explicit ``deps=None``.
_UNSET_DEPS: Any = object()


# ---------------------------------------------------------------------------
# TokenUsage
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Accumulated token and call counts."""

    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            llm_calls=self.llm_calls + other.llm_calls,
            cached_input_tokens=self.cached_input_tokens + other.cached_input_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
        )

    def __sub__(self, other: TokenUsage) -> TokenUsage:
        """Return the field-wise difference ``self - other``.

        Useful for computing the delta between two :class:`CostTracker`
        snapshots (e.g. per-step cost attribution).  No clamping is applied,
        so callers that subtract a later snapshot from an earlier one can
        observe negative fields.
        """
        return TokenUsage(
            input_tokens=self.input_tokens - other.input_tokens,
            output_tokens=self.output_tokens - other.output_tokens,
            llm_calls=self.llm_calls - other.llm_calls,
            cached_input_tokens=self.cached_input_tokens - other.cached_input_tokens,
            cache_write_tokens=self.cache_write_tokens - other.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens - other.reasoning_tokens,
        )


# ---------------------------------------------------------------------------
# PatternResult
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PatternResult(Generic[T]):
    """Result returned by every reasoning pattern.

    ``metadata`` keys vary by pattern. Each pattern documents its own keys in its
    function docstring. Do not rely on undocumented keys — they are private.
    """

    value: T
    score: float | None = None
    cost: TokenUsage = field(default_factory=TokenUsage)
    metadata: MappingProxyType[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def __str__(self) -> str:
        return str(self.value)


# ---------------------------------------------------------------------------
# Stream events and StreamingPatternResult
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TextDeltaEvent:
    """An incremental text delta emitted by the model during streaming."""

    delta: str
    round: int = 1


@dataclass(frozen=True, slots=True)
class ToolCallEvent:
    """A completed, validated tool call requested by the model."""

    tool_call: ToolCall
    round: int = 1


@dataclass(frozen=True, slots=True)
class ToolResultEvent:
    """The observation produced by executing, blocking, or rejecting a tool call."""

    tool_call_id: str
    tool_name: str
    content: str
    round: int = 1
    blocked: bool = False
    rejected: bool = False


@dataclass(frozen=True, slots=True)
class RoundCompleteEvent:
    """Emitted when a model round finishes in a streaming loop."""

    round: int
    finish_reason: str = "stop"
    has_tool_calls: bool = False
    cost: TokenUsage = field(default_factory=TokenUsage)
    termination_reason: TerminationReason | None = None


@dataclass(frozen=True, slots=True)
class StructuredDeltaEvent(Generic[T]):
    """A partial or final validated structured snapshot emitted during streaming."""

    value: T
    is_final: bool = False
    attempt: int = 1
    round: int = 1


StreamEvent: TypeAlias = (
    TextDeltaEvent
    | ToolCallEvent
    | ToolResultEvent
    | RoundCompleteEvent
    | StructuredDeltaEvent[Any]
)
"""Union of typed events emitted by streaming multi-round patterns."""


_UNSET_STREAM: Any = object()


async def _close_stream(stream: AsyncIterator[Any]) -> None:
    """Close *stream* now, if it can be closed, instead of at garbage collection."""
    aclose = getattr(stream, "aclose", None)
    if aclose is not None:
        await aclose()


class _SingleConsumerStream(AsyncIterator[T]):
    """Async iterator enforcing single-consumer ownership across stream views."""

    __slots__ = ("_claimed", "_exhausted", "_iterator", "_name", "_source_factory")

    def __init__(
        self,
        name: str,
        claimed: list[str],
        source_factory: Callable[[], AsyncIterator[T]],
    ) -> None:
        self._name = name
        self._claimed = claimed
        self._source_factory = source_factory
        self._iterator: AsyncIterator[T] | None = None
        self._exhausted = False

    def _acquire(self) -> AsyncIterator[T]:
        if self._exhausted:
            raise RuntimeError(
                f"StreamingPatternResult.{self._name} has already been exhausted; "
                "a stream can only be consumed once."
            )
        if self._iterator is not None:
            return self._iterator
        if self._claimed:
            owner = self._claimed[0]
            raise RuntimeError(
                f"StreamingPatternResult stream has already been claimed by "
                f"{owner!r}; cannot also consume {self._name!r}."
            )
        self._claimed.append(self._name)
        self._iterator = self._source_factory()
        return self._iterator

    def __aiter__(self) -> AsyncIterator[T]:
        self._acquire()
        return self

    async def aclose(self) -> None:
        """Stop the stream early. Usage recorded so far is kept."""
        self._exhausted = True
        if self._iterator is not None:
            await _close_stream(self._iterator)

    async def __anext__(self) -> T:
        if self._exhausted:
            raise StopAsyncIteration
        iterator = self._acquire()
        try:
            return await iterator.__anext__()
        except StopAsyncIteration:
            self._exhausted = True
            raise


def _empty_usage() -> TokenUsage:
    """Default usage source for a result whose stream has not been drained."""
    return TokenUsage()


@dataclass(frozen=True, slots=True)
class StreamingPatternResult:
    """Result of a streaming pattern call — live text, structured snapshots, or events.

    Unlike :class:`PatternResult`, output arrives incrementally through
    :attr:`text_stream` (incremental text chunks), :attr:`structured_stream`
    (partial and final :class:`StructuredDeltaEvent` snapshots), or
    :attr:`event_stream` (all typed :data:`StreamEvent` instances covering text
    deltas, structured snapshots, completed tool calls, tool results, and round
    completions).  Single-consumer semantics are enforced across
    ``text_stream``, ``structured_stream``, and ``event_stream`` so a caller
    cannot split or double-drain the underlying iterator.

    Token usage is only known once the provider emits its final usage frames,
    so :attr:`cost` is **not** meaningful until the chosen stream has been
    consumed; reading it earlier returns whatever has been recorded so far
    (typically zero).

    The object itself is immutable — :attr:`cost` is a live view over the
    originating cost tracker rather than a stored snapshot, which is how a
    frozen result can surface usage that is populated only after the stream
    drains.
    """

    text_stream: AsyncIterator[str] = field(
        default=cast("AsyncIterator[str]", _UNSET_STREAM)
    )
    metadata: MappingProxyType[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # Callable indirection (rather than a stored TokenUsage) lets a frozen
    # result reflect usage recorded *after* construction, once the stream is
    # drained. Defaults to an empty snapshot for directly-constructed results.
    _usage_source: Callable[[], TokenUsage] = _empty_usage
    event_stream: AsyncIterator[StreamEvent] = field(
        default=cast("AsyncIterator[StreamEvent]", _UNSET_STREAM)
    )
    structured_stream: AsyncIterator[StructuredDeltaEvent[Any]] = field(
        init=False,
        repr=False,
        compare=False,
        hash=False,
    )
    _claimed: list[str] = field(
        default_factory=list, init=False, repr=False, compare=False, hash=False
    )

    def __post_init__(self) -> None:
        has_text = self.text_stream is not _UNSET_STREAM
        has_events = self.event_stream is not _UNSET_STREAM
        if has_text and has_events:
            raise ValueError(
                "StreamingPatternResult accepts text_stream or event_stream, not both"
            )
        if not has_text and not has_events:
            raise ValueError(
                "StreamingPatternResult requires either text_stream or event_stream"
            )

        claimed = self._claimed
        usage_source = self._usage_source

        if has_events:
            raw_events = self.event_stream

            async def _project_text() -> AsyncIterator[str]:
                try:
                    async for event in raw_events:
                        if isinstance(event, TextDeltaEvent):
                            yield event.delta
                finally:
                    await _close_stream(raw_events)

            async def _project_structured_from_events() -> AsyncIterator[
                StructuredDeltaEvent[Any]
            ]:
                try:
                    async for event in raw_events:
                        if isinstance(event, StructuredDeltaEvent):
                            yield event
                finally:
                    await _close_stream(raw_events)

            object.__setattr__(
                self,
                "event_stream",
                _SingleConsumerStream("event_stream", claimed, lambda: raw_events),
            )
            object.__setattr__(
                self,
                "text_stream",
                _SingleConsumerStream("text_stream", claimed, _project_text),
            )
            object.__setattr__(
                self,
                "structured_stream",
                _SingleConsumerStream(
                    "structured_stream", claimed, _project_structured_from_events
                ),
            )
        else:
            raw_text = self.text_stream

            async def _project_events() -> AsyncIterator[StreamEvent]:
                try:
                    async for chunk in raw_text:
                        yield TextDeltaEvent(delta=chunk, round=1)
                finally:
                    await _close_stream(raw_text)
                yield RoundCompleteEvent(
                    round=1,
                    finish_reason="stop",
                    has_tool_calls=False,
                    cost=usage_source(),
                    termination_reason=TerminationReason.NATURAL,
                )

            async def _project_structured_from_text() -> AsyncIterator[
                StructuredDeltaEvent[Any]
            ]:
                try:
                    async for _ in raw_text:
                        pass
                finally:
                    await _close_stream(raw_text)
                if False:  # pragma: no cover - marks async generator type
                    yield StructuredDeltaEvent(value=None)

            object.__setattr__(
                self,
                "text_stream",
                _SingleConsumerStream("text_stream", claimed, lambda: raw_text),
            )
            object.__setattr__(
                self,
                "event_stream",
                _SingleConsumerStream("event_stream", claimed, _project_events),
            )
            object.__setattr__(
                self,
                "structured_stream",
                _SingleConsumerStream(
                    "structured_stream", claimed, _project_structured_from_text
                ),
            )

    @property
    def cost(self) -> TokenUsage:
        """Token usage recorded so far — accurate once the stream is drained."""
        return self._usage_source()


# ---------------------------------------------------------------------------
# RunContext
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RunContext(Generic[DepsT]):
    """Read-only per-tool-call execution context carrying runtime dependencies.

    Declare a parameter annotated as ``RunContext`` or ``RunContext[MyDeps]`` on
    a :func:`tool` function to receive request-scoped dependencies (such as a
    database session or HTTP client) passed via ``deps=`` to :func:`react_loop`
    or :func:`stream_react_loop`.

    The ``RunContext`` parameter is excluded from generated tool JSON Schemas so
    models never see or populate runtime dependencies, and it is never included
    in trace events, approval requests, or checkpoints.
    """

    deps: DepsT
    round_num: int = 1
    tool_call_id: str = ""
    tool_name: str = ""


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Tool:
    """Describes a tool available for LLM tool-calling.

    ``parameters`` is a JSON Schema mapping describing the function arguments.
    Automatically wrapped in a read-only proxy.
    ``execute`` is the async callable invoked when the LLM requests this tool.
    ``context_param`` names the injected :class:`RunContext` parameter when the
    tool accepts runtime dependencies, and ``context_required`` records whether
    that parameter lacks a default value.
    """

    name: str
    description: str
    parameters: Mapping[str, Any]
    execute: Callable[..., Awaitable[str]]
    timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS
    context_param: str | None = None
    context_required: bool = False

    def __post_init__(self) -> None:
        """Wrap ``parameters`` in a read-only proxy to enforce immutability."""
        if not isinstance(self.parameters, MappingProxyType):
            object.__setattr__(
                self, "parameters", MappingProxyType(dict(self.parameters))
            )
        if self.context_required and self.context_param is None:
            raise ValueError("Tool with context_required=True must set context_param.")

    def to_schema(self) -> dict[str, Any]:
        """Return the OpenAI-compatible function tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": dict(self.parameters),
            },
        }

    @classmethod
    def from_function(
        cls,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
    ) -> Tool:
        """Build a :class:`Tool` from a typed sync or async Python function.

        Inspects *fn*'s signature, type annotations, and docstring using only
        the Python standard library. Synchronous functions are executed off the
        event loop via :func:`asyncio.to_thread`; async functions are awaited
        directly. Non-string return values are serialized with :func:`json.dumps`
        (using :func:`dataclasses.asdict` for dataclasses) with ``str(value)``
        fallback.

        A single parameter annotated as :class:`RunContext` or
        ``RunContext[T]`` (optionally wrapped in ``Annotated``) is treated as
        runtime dependency injection and excluded from the generated JSON
        Schema.

        Args:
            fn: Typed synchronous or asynchronous callable to wrap.
            name: Optional tool name override (defaults to ``fn.__name__``).
            description: Optional description override (defaults to docstring
                summary).
            timeout: Per-call timeout in seconds.

        Returns:
            A frozen :class:`Tool` instance ready for :func:`react_loop`.
        """
        (
            tool_name,
            tool_description,
            parameters,
            execute,
            context_param,
            context_required,
        ) = build_tool_spec(
            fn, name=name, description=description, context_type=RunContext
        )
        return cls(
            name=tool_name,
            description=tool_description,
            parameters=parameters,
            execute=execute,
            timeout=timeout,
            context_param=context_param,
            context_required=context_required,
        )


@overload
def tool(fn: Callable[..., Any], /) -> Tool: ...


@overload
def tool(
    fn: None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
) -> Callable[[Callable[..., Any]], Tool]: ...


def tool(
    fn: Callable[..., Any] | None = None,
    /,
    *,
    name: str | None = None,
    description: str | None = None,
    timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
) -> Tool | Callable[[Callable[..., Any]], Tool]:
    """Decorate a typed sync or async function into a :class:`Tool`.

    Supports both bare ``@tool`` and parameterized
    ``@tool(name=..., description=..., timeout=...)`` forms.

    Args:
        fn: Function to decorate when used as bare ``@tool``.
        name: Optional tool name override (defaults to ``fn.__name__``).
        description: Optional description override (defaults to docstring
            summary).
        timeout: Per-call timeout in seconds.

    Returns:
        A frozen :class:`Tool` instance (bare form) or a decorator returning
        a :class:`Tool` (parameterized form).
    """

    def _decorator(target: Callable[..., Any]) -> Tool:
        return Tool.from_function(
            target,
            name=name,
            description=description,
            timeout=timeout,
        )

    if fn is not None:
        return _decorator(fn)
    return _decorator


# ---------------------------------------------------------------------------
# VotingStrategy
# ---------------------------------------------------------------------------


class VotingStrategy(StrEnum):
    """Strategy for consensus voting."""

    MAJORITY = "majority"
    UNANIMOUS = "unanimous"


# ---------------------------------------------------------------------------
# TerminationReason
# ---------------------------------------------------------------------------


class TerminationReason(StrEnum):
    """Why a loop pattern stopped iterating.

    Surfaced in :class:`PatternResult` ``metadata["termination_reason"]`` so
    callers can distinguish a clean finish from an iteration-cap truncation
    without catching exceptions.

    Members:
        NATURAL: The loop reached a stopping condition before the cap
            (e.g. the LLM returned no tool calls in ``react_loop``).
        MAX_ITERATIONS: The iteration cap was reached before the loop
            stopped naturally.  For ``react_loop`` this means the LLM never
            returned a tool-call-free response within ``max_rounds``.
    """

    NATURAL = "natural"
    MAX_ITERATIONS = "max_iterations"


# ---------------------------------------------------------------------------
# Evaluator
# ---------------------------------------------------------------------------

Evaluator: TypeAlias = Callable[[str, "LLMProvider"], Awaitable[float]]
"""Async callable that scores a response string on [0.0, 1.0]."""


# ---------------------------------------------------------------------------
# CheckpointCallback
# ---------------------------------------------------------------------------

CheckpointCallback: TypeAlias = Callable[
    [int, dict[str, Any]],
    Awaitable[None] | None,
]
"""Callback invoked at loop checkpoints with ``(index, state)``.

``index`` is the 0-based iteration/round number and ``state`` is a
JSON-serializable snapshot of loop progress.  The callback may be either
synchronous (returning ``None``) or asynchronous (returning an awaitable);
pattern loops await the result when one is returned.  Exceptions raised by
the callback are logged and swallowed so a failing checkpoint never aborts
the loop.
"""
