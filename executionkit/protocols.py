"""Provider contract: response value types and structural protocols (kernel layer)."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from executionkit.errors import ProviderError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

MAX_PROVIDER_REPORTED_TOKENS = 1_000_000_000

# Active per-attempt flag installed by FallbackProvider._stream() so streaming
# transports can signal that non-text output (such as tool-call deltas) has
# arrived without altering the StreamingProvider.stream() signature.
_STREAM_COMMITTED: ContextVar[list[bool] | None] = ContextVar(
    "_STREAM_COMMITTED", default=None
)


def _mark_stream_committed() -> None:
    """Mark the current streaming attempt as having emitted committed output."""
    flag = _STREAM_COMMITTED.get()
    if flag is not None:
        flag[0] = True


def _usage_int(value: Any, field_name: str) -> int:
    """Return a bounded non-negative integer token count."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ProviderError(f"{field_name} usage must be an integer")
    if value < 0:
        raise ProviderError(f"{field_name} usage cannot be negative")
    if value > MAX_PROVIDER_REPORTED_TOKENS:
        raise ProviderError(f"{field_name} usage is unreasonably large")
    return value


def _optional_usage_int(usage: Mapping[str, Any], key: str) -> int | None:
    """Return a validated integer for ``usage[key]`` when present and non-None."""
    if key not in usage or usage[key] is None:
        return None
    return _usage_int(usage[key], key)


def _nested_usage_int(
    usage: Mapping[str, Any], parent_key: str, child_key: str
) -> int | None:
    """Return a validated integer for ``usage[parent_key][child_key]`` when present."""
    details = usage.get(parent_key)
    if not isinstance(details, Mapping):
        return None
    if child_key not in details or details[child_key] is None:
        return None
    return _usage_int(details[child_key], f"{parent_key}.{child_key}")


def _extract_cached_input_tokens(usage: Mapping[str, Any]) -> int | None:
    """Extract cached input token count from Anthropic or OpenAI usage payloads."""
    anthropic_cached = _optional_usage_int(usage, "cache_read_input_tokens")
    if anthropic_cached is not None:
        return anthropic_cached
    chat_cached = _nested_usage_int(usage, "prompt_tokens_details", "cached_tokens")
    if chat_cached is not None:
        return chat_cached
    return _nested_usage_int(usage, "input_tokens_details", "cached_tokens")


def _extract_cache_write_tokens(usage: Mapping[str, Any]) -> int | None:
    """Extract cache-creation input token count from Anthropic usage payloads."""
    return _optional_usage_int(usage, "cache_creation_input_tokens")


def _extract_reasoning_tokens(usage: Mapping[str, Any]) -> int | None:
    """Extract reasoning token count from OpenAI completion/output usage details."""
    chat_reasoning = _nested_usage_int(
        usage, "completion_tokens_details", "reasoning_tokens"
    )
    if chat_reasoning is not None:
        return chat_reasoning
    return _nested_usage_int(usage, "output_tokens_details", "reasoning_tokens")


@dataclass(frozen=True, slots=True)
class ToolCall:
    """A single tool invocation extracted from an LLM response."""

    id: str
    name: str
    # Declared as Mapping so callers receive a read-only view; __post_init__
    # wraps any plain dict in MappingProxyType.  ``**tc.arguments`` unpacking
    # still works because MappingProxyType supports the mapping protocol.
    arguments: Mapping[str, Any]

    def __post_init__(self) -> None:
        """Wrap ``arguments`` in a read-only proxy to enforce immutability."""
        if not isinstance(self.arguments, MappingProxyType):
            object.__setattr__(
                self, "arguments", MappingProxyType(dict(self.arguments))
            )


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Parsed LLM completion response.

    Handles both OpenAI (``prompt_tokens`` / ``completion_tokens``) and
    Anthropic (``input_tokens`` / ``output_tokens``) usage key formats.

    The library redacts ``content`` before emitting it in any trace it owns.
    ``raw`` is the verbatim, *unredacted* provider payload and is therefore
    caller-owned: the library never emits it, and a caller that logs or traces
    ``raw`` is responsible for redacting any credentials it may contain.
    """

    content: str
    tool_calls: tuple[ToolCall, ...] = field(default_factory=tuple)
    finish_reason: str = "stop"
    usage: MappingProxyType[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )
    # Unredacted, caller-owned provider payload — see the class docstring.
    raw: Any = None

    @property
    def input_tokens(self) -> int:
        u = self.usage
        if "input_tokens" in u:
            base = _usage_int(u["input_tokens"], "input_tokens")
            cache_read = _optional_usage_int(u, "cache_read_input_tokens")
            cache_write = _optional_usage_int(u, "cache_creation_input_tokens")
            if cache_read is not None or cache_write is not None:
                return base + (cache_read or 0) + (cache_write or 0)
            return base
        if "prompt_tokens" in u:
            return _usage_int(u["prompt_tokens"], "prompt_tokens")
        cache_read = _optional_usage_int(u, "cache_read_input_tokens")
        cache_write = _optional_usage_int(u, "cache_creation_input_tokens")
        if cache_read is not None or cache_write is not None:
            return (cache_read or 0) + (cache_write or 0)
        return 0

    @property
    def output_tokens(self) -> int:
        u = self.usage
        if "output_tokens" in u:
            return _usage_int(u["output_tokens"], "output_tokens")
        return _usage_int(u.get("completion_tokens", 0), "completion_tokens")

    @property
    def cached_input_tokens(self) -> int:
        value = _extract_cached_input_tokens(self.usage)
        return 0 if value is None else value

    @property
    def cache_write_tokens(self) -> int:
        value = _extract_cache_write_tokens(self.usage)
        return 0 if value is None else value

    @property
    def reasoning_tokens(self) -> int:
        value = _extract_reasoning_tokens(self.usage)
        return 0 if value is None else value

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    @property
    def was_truncated(self) -> bool:
        return self.finish_reason in {"length", "max_tokens"}


# ---------------------------------------------------------------------------
# Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class LLMProvider(Protocol):
    """Structural protocol for any LLM backend.

    Any class with a matching ``complete`` signature satisfies this protocol
    via structural subtyping (PEP 544) — no explicit inheritance required.
    """

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse: ...


@runtime_checkable
class ToolCallingProvider(LLMProvider, Protocol):
    """Extension of ``LLMProvider`` for providers that support tool calling.

    The built-in :class:`Provider` satisfies this protocol via its
    ``supports_tools`` attribute. Pass it to :func:`react_loop` for
    tool-calling patterns.
    """

    supports_tools: Literal[True]


@runtime_checkable
class StreamingProvider(LLMProvider, Protocol):
    """Extension of ``LLMProvider`` for providers that can stream completions.

    A streaming provider yields incremental text deltas via :meth:`stream`
    instead of returning a single :class:`LLMResponse`.  ``stream`` is a normal
    (non-``async``) method that *returns* an async iterator — call it without
    ``await`` and consume the result with ``async for``.  Satisfied
    structurally (PEP 544); the built-in :class:`Provider` and the test
    :class:`~executionkit._mock.MockProvider` both implement it.
    """

    def stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        usage_sink: list[LLMResponse] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]: ...


def _provider_supports_tools(provider: object) -> bool:
    """Return True only when *provider* both structurally satisfies
    ``ToolCallingProvider`` AND has ``supports_tools`` set to ``True``.

    ``@runtime_checkable`` protocols only verify that the required
    attribute *exists*, not that its value is ``True``.  A wrapper with
    ``supports_tools = False`` would pass ``isinstance(p, ToolCallingProvider)``
    — this helper closes that gap so both ``kit.py`` and ``react_loop.py``
    use a single, consistent capability check.
    """
    return isinstance(provider, ToolCallingProvider) and (
        getattr(provider, "supports_tools", False) is True
    )
