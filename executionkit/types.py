"""Core value types for ExecutionKit.

The dataclasses in this module are frozen and slotted. Freezing prevents field
reassignment; it does not make caller-supplied nested objects immutable.
"""

from __future__ import annotations

import base64
import mimetypes
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Generic,
    Literal,
    TypeAlias,
    TypeVar,
    cast,
    overload,
)
from urllib.parse import urlparse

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


# ---------------------------------------------------------------------------
# Multimodal content parts
# ---------------------------------------------------------------------------

DEFAULT_MAX_MEDIA_BYTES: Final[int] = 20 * 1024 * 1024
"""Default maximum inline media payload size in bytes (20 MiB)."""

ImageDetail: TypeAlias = Literal["auto", "low", "high"]
"""Allowed OpenAI ``image_url.detail`` levels."""

_VALID_IMAGE_DETAILS: Final[frozenset[str]] = frozenset({"auto", "low", "high"})

_SUPPORTED_IMAGE_MIME_TYPES: Final[frozenset[str]] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
    }
)

_AUDIO_MIME_TO_FORMAT: Final[dict[str, str]] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/webm": "webm",
    "audio/aac": "aac",
}

_SUPPORTED_AUDIO_FORMATS: Final[frozenset[str]] = frozenset(
    _AUDIO_MIME_TO_FORMAT.values()
)

_SUPPORTED_DOCUMENT_MIME_TYPES: Final[frozenset[str]] = frozenset(
    {
        "application/pdf",
        "text/plain",
        "text/csv",
        "text/markdown",
        "text/html",
        "application/json",
        "application/xml",
        "text/xml",
    }
)

# Canonical suffix mappings checked before stdlib mimetypes so MIME resolution
# is deterministic across Linux/macOS/Windows where OS registries differ or
# return non-canonical types (e.g. .flac -> audio/x-flac, .csv ->
# application/vnd.ms-excel, .webm -> video/webm, .aac -> audio/vnd.dlna.adts).
_CANONICAL_SUFFIX_MIME_TYPES: Final[dict[str, str]] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".html": "text/html",
    ".json": "application/json",
    ".xml": "application/xml",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".webm": "audio/webm",
    ".aac": "audio/aac",
}


def _validate_max_bytes(max_bytes: int) -> None:
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be >= 1, got {max_bytes}")


def _validate_media_bytes(data: bytes, *, max_bytes: int, kind: str) -> None:
    _validate_max_bytes(max_bytes)
    if not isinstance(data, bytes):
        raise ValueError(f"{kind} data must be bytes, got {type(data).__name__}")
    if not data:
        raise ValueError(f"{kind} data must not be empty")
    if len(data) > max_bytes:
        raise ValueError(
            f"{kind} payload size ({len(data)} bytes) exceeds maximum allowed "
            f"size ({max_bytes} bytes)"
        )


def _read_media_file(
    path: str | Path, *, max_bytes: int, kind: str
) -> tuple[Path, bytes]:
    _validate_max_bytes(max_bytes)
    file_path = Path(path)
    if not file_path.exists():
        raise ValueError(f"{kind} file not found: {file_path}")
    if not file_path.is_file():
        raise ValueError(f"{kind} path is not a regular file: {file_path}")
    size = file_path.stat().st_size
    if size == 0:
        raise ValueError(f"{kind} file is empty: {file_path}")
    if size > max_bytes:
        raise ValueError(
            f"{kind} file size ({size} bytes) exceeds maximum allowed size "
            f"({max_bytes} bytes): {file_path}"
        )
    return file_path, file_path.read_bytes()


def _guess_media_type(name: str | Path) -> str | None:
    if isinstance(name, Path):
        suffix = name.suffix.lower()
    else:
        parsed = urlparse(name)
        suffix = (
            PurePosixPath(parsed.path).suffix.lower()
            if parsed.scheme in {"http", "https"}
            else Path(name).suffix.lower()
        )
    canonical = _CANONICAL_SUFFIX_MIME_TYPES.get(suffix)
    if canonical is not None:
        return canonical
    guessed, _ = mimetypes.guess_type(str(name))
    return guessed.lower() if guessed else None


def _validate_url(url: str, *, allow_data_prefix: str | None = None) -> str:
    stripped = url.strip()
    if not stripped:
        raise ValueError("URL must not be empty")
    parsed = urlparse(stripped)
    if parsed.scheme in {"http", "https"}:
        if not parsed.netloc:
            raise ValueError(f"URL is missing host: {url!r}")
        return stripped
    if allow_data_prefix is not None and stripped.startswith(allow_data_prefix):
        return stripped
    allowed = (
        f"http://, https://, or {allow_data_prefix}"
        if allow_data_prefix is not None
        else "http:// or https://"
    )
    raise ValueError(f"URL must start with {allowed}; got {url!r}")


@dataclass(frozen=True, slots=True)
class TextPart:
    """Plain text content block for multimodal user prompts."""

    text: str

    def to_content_block(self) -> dict[str, Any]:
        """Serialize to an OpenAI-compatible ``text`` content block."""
        return {"type": "text", "text": self.text}


@dataclass(frozen=True, slots=True)
class ImagePart:
    """Image content block serialized as an OpenAI ``image_url`` part.

    Construct via :meth:`from_url`, :meth:`from_bytes`, or :meth:`from_path`.
    """

    url: str
    detail: ImageDetail | None = None
    media_type: str | None = None

    def __post_init__(self) -> None:
        if not self.url or not self.url.strip():
            raise ValueError("ImagePart.url must not be empty")
        if self.detail is not None and self.detail not in _VALID_IMAGE_DETAILS:
            raise ValueError(
                f"ImagePart.detail must be one of {sorted(_VALID_IMAGE_DETAILS)}, "
                f"got {self.detail!r}"
            )

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        detail: ImageDetail | None = None,
    ) -> ImagePart:
        """Build an :class:`ImagePart` from an ``http(s)://`` or ``data:image/`` URL."""
        validated = _validate_url(url, allow_data_prefix="data:image/")
        return cls(url=validated, detail=detail)

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        *,
        media_type: str,
        detail: ImageDetail | None = None,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> ImagePart:
        """Build an :class:`ImagePart` from raw image bytes encoded as a data URI."""
        _validate_media_bytes(data, max_bytes=max_bytes, kind="Image")
        normalized = media_type.strip().lower()
        if normalized not in _SUPPORTED_IMAGE_MIME_TYPES:
            raise ValueError(
                f"Unsupported image MIME type {media_type!r}; expected one of "
                f"{sorted(_SUPPORTED_IMAGE_MIME_TYPES)}"
            )
        encoded = base64.b64encode(data).decode("ascii")
        return cls(
            url=f"data:{normalized};base64,{encoded}",
            detail=detail,
            media_type=normalized,
        )

    @classmethod
    def from_path(
        cls,
        path: str | Path,
        *,
        media_type: str | None = None,
        detail: ImageDetail | None = None,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> ImagePart:
        """Build an :class:`ImagePart` by reading and base64-encoding a local file."""
        file_path, data = _read_media_file(path, max_bytes=max_bytes, kind="Image")
        resolved_type = media_type or _guess_media_type(file_path)
        if not resolved_type:
            raise ValueError(f"Could not determine image MIME type for {file_path}")
        return cls.from_bytes(
            data,
            media_type=resolved_type,
            detail=detail,
            max_bytes=max_bytes,
        )

    def to_content_block(self) -> dict[str, Any]:
        """Serialize to an OpenAI-compatible ``image_url`` content block."""
        image_url: dict[str, Any] = {"url": self.url}
        if self.detail is not None:
            image_url["detail"] = self.detail
        return {"type": "image_url", "image_url": image_url}


@dataclass(frozen=True, slots=True)
class AudioPart:
    """Audio content block serialized as an OpenAI ``input_audio`` part.

    Construct via :meth:`from_bytes`, :meth:`from_path`, or :meth:`from_url`.
    """

    data: str
    format: str
    media_type: str | None = None

    def __post_init__(self) -> None:
        if not self.data or not self.data.strip():
            raise ValueError("AudioPart.data must not be empty")
        normalized_format = self.format.strip().lower()
        if normalized_format not in _SUPPORTED_AUDIO_FORMATS:
            raise ValueError(
                f"Unsupported audio format {self.format!r}; expected one of "
                f"{sorted(_SUPPORTED_AUDIO_FORMATS)}"
            )
        if normalized_format != self.format:
            object.__setattr__(self, "format", normalized_format)

    @classmethod
    def _resolve_audio_format(cls, media_type: str) -> tuple[str, str]:
        normalized = media_type.strip().lower()
        audio_format = _AUDIO_MIME_TO_FORMAT.get(normalized)
        if audio_format is None:
            raise ValueError(
                f"Unsupported audio MIME type {media_type!r}; expected one of "
                f"{sorted(_AUDIO_MIME_TO_FORMAT)}"
            )
        return normalized, audio_format

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        media_type: str | None = None,
    ) -> AudioPart:
        """Build an :class:`AudioPart` referencing an ``http(s)://`` audio URL."""
        validated = _validate_url(url)
        resolved_type = media_type or _guess_media_type(validated)
        if not resolved_type:
            raise ValueError(f"Could not determine audio MIME type for {url!r}")
        normalized, audio_format = cls._resolve_audio_format(resolved_type)
        return cls(data=validated, format=audio_format, media_type=normalized)

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        *,
        media_type: str,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> AudioPart:
        """Build an :class:`AudioPart` from raw audio bytes encoded as base64."""
        _validate_media_bytes(data, max_bytes=max_bytes, kind="Audio")
        normalized, audio_format = cls._resolve_audio_format(media_type)
        encoded = base64.b64encode(data).decode("ascii")
        return cls(data=encoded, format=audio_format, media_type=normalized)

    @classmethod
    def from_path(
        cls,
        path: str | Path,
        *,
        media_type: str | None = None,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> AudioPart:
        """Build an :class:`AudioPart` by reading and base64-encoding a local file."""
        file_path, data = _read_media_file(path, max_bytes=max_bytes, kind="Audio")
        resolved_type = media_type or _guess_media_type(file_path)
        if not resolved_type:
            raise ValueError(f"Could not determine audio MIME type for {file_path}")
        return cls.from_bytes(data, media_type=resolved_type, max_bytes=max_bytes)

    def to_content_block(self) -> dict[str, Any]:
        """Serialize to an OpenAI-compatible ``input_audio`` content block."""
        return {
            "type": "input_audio",
            "input_audio": {
                "data": self.data,
                "format": self.format,
            },
        }


@dataclass(frozen=True, slots=True)
class DocumentPart:
    """Document content block serialized as an OpenAI ``file`` part.

    Construct via :meth:`from_url`, :meth:`from_bytes`, or :meth:`from_path`.
    """

    file_data: str
    filename: str | None = None
    media_type: str | None = None

    def __post_init__(self) -> None:
        if not self.file_data or not self.file_data.strip():
            raise ValueError("DocumentPart.file_data must not be empty")

    @classmethod
    def _validate_document_mime(cls, media_type: str) -> str:
        normalized = media_type.strip().lower()
        if normalized not in _SUPPORTED_DOCUMENT_MIME_TYPES:
            raise ValueError(
                f"Unsupported document MIME type {media_type!r}; expected one of "
                f"{sorted(_SUPPORTED_DOCUMENT_MIME_TYPES)}"
            )
        return normalized

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        filename: str | None = None,
        media_type: str | None = None,
    ) -> DocumentPart:
        """Build a :class:`DocumentPart` from an ``http(s)://`` or ``data:`` URL."""
        validated = _validate_url(url, allow_data_prefix="data:")
        normalized: str | None = None
        if media_type is not None:
            normalized = cls._validate_document_mime(media_type)
        return cls(file_data=validated, filename=filename, media_type=normalized)

    @classmethod
    def from_bytes(
        cls,
        data: bytes,
        *,
        media_type: str,
        filename: str | None = None,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> DocumentPart:
        """Build a :class:`DocumentPart` from raw document bytes as a data URI."""
        _validate_media_bytes(data, max_bytes=max_bytes, kind="Document")
        normalized = cls._validate_document_mime(media_type)
        encoded = base64.b64encode(data).decode("ascii")
        return cls(
            file_data=f"data:{normalized};base64,{encoded}",
            filename=filename,
            media_type=normalized,
        )

    @classmethod
    def from_path(
        cls,
        path: str | Path,
        *,
        media_type: str | None = None,
        filename: str | None = None,
        max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    ) -> DocumentPart:
        """Build a :class:`DocumentPart` by reading and base64-encoding a local file."""
        file_path, data = _read_media_file(path, max_bytes=max_bytes, kind="Document")
        resolved_type = media_type or _guess_media_type(file_path)
        if not resolved_type:
            raise ValueError(f"Could not determine document MIME type for {file_path}")
        return cls.from_bytes(
            data,
            media_type=resolved_type,
            filename=filename if filename is not None else file_path.name,
            max_bytes=max_bytes,
        )

    def to_content_block(self) -> dict[str, Any]:
        """Serialize to an OpenAI-compatible ``file`` content block."""
        file_payload: dict[str, Any] = {"file_data": self.file_data}
        if self.filename is not None:
            file_payload["filename"] = self.filename
        return {"type": "file", "file": file_payload}


ContentPart: TypeAlias = TextPart | ImagePart | AudioPart | DocumentPart
"""Union of typed multimodal content parts accepted in user prompts."""

UserPrompt: TypeAlias = str | Sequence[str | ContentPart]
"""Prompt input accepted by patterns: a plain string or sequence of text/media parts."""
