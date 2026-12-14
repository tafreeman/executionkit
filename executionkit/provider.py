"""LLM provider, response types, and error hierarchy.

Implements a single ``Provider`` class that speaks the OpenAI-compatible
``/chat/completions`` JSON format over stdlib ``urllib`` (or optional
``httpx``).  Also defines the ``LLMProvider`` structural protocol, frozen value
types (``LLMResponse``, ``ToolCall``), and re-exports the 9-class error tree.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence
    from types import TracebackType

from executionkit._http_transport import (
    HTTP_ERROR_THRESHOLD as HTTP_ERROR_THRESHOLD,
)
from executionkit._http_transport import (
    _classify_http_error as _classify_http_error,
)
from executionkit._http_transport import (
    _format_http_error as _format_http_error,
)
from executionkit._http_transport import (
    _load_json as _load_json,
)
from executionkit._http_transport import (
    _parse_retry_after as _parse_retry_after,
)
from executionkit._http_transport import (
    _redact_sensitive as _redact_sensitive,
)
from executionkit._http_transport import (
    post_httpx,
    post_urllib,
    prepare_json_request,
    stream_httpx,
    stream_urllib,
    validate_base_url_scheme,
)
from executionkit._sse_stream import (
    _extract_stream_delta as _extract_stream_delta,
)
from executionkit._sse_stream import (
    _parse_sse_line as _parse_sse_line,
)
from executionkit._sse_stream import (
    extract_usage_payload,
    iter_sse_deltas,
)

# Re-export the error hierarchy from errors.py using the `Name as Name` idiom
# so ruff/mypy recognise these as intentional public re-exports.
# Existing `from executionkit.provider import XError` imports continue to work.
# Ref: PEP 387 backwards-compat — https://peps.python.org/pep-0387/
from executionkit.errors import BudgetExhaustedError as BudgetExhaustedError
from executionkit.errors import ConsensusFailedError as ConsensusFailedError
from executionkit.errors import ExecutionKitError as ExecutionKitError
from executionkit.errors import LLMError as LLMError
from executionkit.errors import MaxIterationsError as MaxIterationsError
from executionkit.errors import PatternError as PatternError
from executionkit.errors import PermanentError as PermanentError
from executionkit.errors import ProviderError as ProviderError
from executionkit.errors import RateLimitError as RateLimitError
from executionkit.observability import llm_span, record_llm_span_attributes

# ---------------------------------------------------------------------------
# httpx availability probe (done once at import time)
# ---------------------------------------------------------------------------

try:
    import httpx as _httpx

    _HTTPX_AVAILABLE = True
except ImportError:
    _httpx = None  # type: ignore[assignment]
    _HTTPX_AVAILABLE = False

# ---------------------------------------------------------------------------
# Value types
# ---------------------------------------------------------------------------

MAX_PROVIDER_REPORTED_TOKENS = 1_000_000_000


def _usage_int(value: Any, field_name: str) -> int:
    """Return a bounded non-negative integer token count."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ProviderError(f"{field_name} usage must be an integer")
    if value < 0:
        raise ProviderError(f"{field_name} usage cannot be negative")
    if value > MAX_PROVIDER_REPORTED_TOKENS:
        raise ProviderError(f"{field_name} usage is unreasonably large")
    return value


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
            return _usage_int(u["input_tokens"], "input_tokens")
        return _usage_int(u.get("prompt_tokens", 0), "prompt_tokens")

    @property
    def output_tokens(self) -> int:
        u = self.usage
        if "output_tokens" in u:
            return _usage_int(u["output_tokens"], "output_tokens")
        return _usage_int(u.get("completion_tokens", 0), "completion_tokens")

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


# ---------------------------------------------------------------------------
# Concrete provider
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Provider:
    """HTTP client for OpenAI-compatible chat-completions endpoints.

    The client sends and parses JSON without a provider SDK. Endpoint and model
    compatibility remain the caller's responsibility.
    """

    base_url: str
    model: str
    api_key: str = ""
    default_temperature: float = 0.7
    default_max_tokens: int = 4096
    timeout: float = 120.0
    # supports_tools is Literal[True] for this concrete HTTP client because
    # it always speaks the OpenAI tool-calling wire format.
    supports_tools: Literal[True] = field(default=True, init=False)
    # Derived state — excluded from repr/eq/hash; initialized only in __post_init__
    _client: Any = field(
        default=None, init=False, repr=False, compare=False, hash=False
    )
    _use_httpx: bool = field(
        default=False, init=False, repr=False, compare=False, hash=False
    )

    def __post_init__(self) -> None:
        validate_base_url_scheme(self.base_url)
        # follow_redirects=False prevents auth-header leakage: a 302 to an
        # internal host would otherwise resend the Authorization header.
        if _HTTPX_AVAILABLE and _httpx is not None:
            object.__setattr__(
                self,
                "_client",
                _httpx.AsyncClient(timeout=self.timeout, follow_redirects=False),
            )
            object.__setattr__(self, "_use_httpx", True)
        else:
            object.__setattr__(self, "_client", None)
            object.__setattr__(self, "_use_httpx", False)

    def __repr__(self) -> str:
        masked = "***" if self.api_key else ""
        return (
            f"Provider(base_url={self.base_url!r}, model={self.model!r}, "
            f"api_key={masked!r})"
        )

    async def aclose(self) -> None:
        """Release the underlying HTTP client."""
        if self._use_httpx and self._client is not None:
            await self._client.aclose()

    async def __aenter__(self) -> Provider:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """POST to ``{base_url}/chat/completions`` and parse the JSON response."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "temperature": (
                temperature if temperature is not None else self.default_temperature
            ),
            "max_tokens": (
                max_tokens if max_tokens is not None else self.default_max_tokens
            ),
        }
        if tools:
            payload["tools"] = list(tools)
        payload.update(kwargs)

        with llm_span(self.model) as span:
            data = await self._post("chat/completions", payload)
            response = self._parse_response(data)
            record_llm_span_attributes(
                span,
                self.model,
                response.input_tokens,
                response.output_tokens,
            )
            return response

    async def _post(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Route to the appropriate HTTP backend."""
        url, body, headers = self._prepare_request(endpoint, payload)
        if self._use_httpx:
            return await self._post_httpx(url, body, headers)
        return await self._post_urllib(url, body, headers)

    def _prepare_request(
        self, endpoint: str, payload: dict[str, Any]
    ) -> tuple[str, bytes, dict[str, str]]:
        """Build the ``(url, body, headers)`` triple for an API request."""
        return prepare_json_request(self.base_url, self.api_key, endpoint, payload)

    async def _post_httpx(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """HTTP POST via ``httpx.AsyncClient`` with connection pooling."""
        return await post_httpx(self._client, _httpx, url, body, headers)

    async def _post_urllib(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """HTTP POST via stdlib ``urllib`` in a thread."""
        return await post_urllib(url, body, headers, timeout=self.timeout)

    def stream(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        usage_sink: list[LLMResponse] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """Stream a completion as live text deltas over OpenAI-compatible SSE.

        Sends ``stream: true`` plus ``stream_options.include_usage`` so the
        server emits a final usage frame.  Yields ``choices[0].delta.content``
        strings as they arrive.  When *usage_sink* is supplied, the final
        :class:`LLMResponse` (carrying token usage) is appended to it once the
        stream drains, so budget-aware callers can record cost afterwards.

        This is a regular method that *returns* an async iterator — call it
        without ``await`` and consume it with ``async for``.
        """
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": list(messages),
            "temperature": (
                temperature if temperature is not None else self.default_temperature
            ),
            "max_tokens": (
                max_tokens if max_tokens is not None else self.default_max_tokens
            ),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            payload["tools"] = list(tools)
        payload.update(kwargs)
        return self._stream(payload, usage_sink)

    async def _stream(
        self,
        payload: dict[str, Any],
        usage_sink: list[LLMResponse] | None,
    ) -> AsyncIterator[str]:
        """Drive the SSE transport, parse frames, and yield content deltas."""
        url, body, headers = self._prepare_request("chat/completions", payload)
        raw_lines = (
            self._stream_httpx(url, body, headers)
            if self._use_httpx
            else self._stream_urllib(url, body, headers)
        )
        final_holder: list[LLMResponse] = []
        with llm_span(self.model) as span:
            async for delta in iter_sse_deltas(
                raw_lines,
                build_response=lambda text, usage, raw: LLMResponse(
                    content=text, usage=usage, raw=raw
                ),
                final_sink=final_holder,
            ):
                yield delta
            final = final_holder[0]
            if usage_sink is not None:
                usage_sink.append(final)
            record_llm_span_attributes(
                span, self.model, final.input_tokens, final.output_tokens
            )

    async def _stream_httpx(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
    ) -> AsyncIterator[str]:
        """Yield raw SSE lines via ``httpx.AsyncClient.stream``."""
        async for line in stream_httpx(self._client, _httpx, url, body, headers):
            yield line

    async def _stream_urllib(
        self,
        url: str,
        body: bytes,
        headers: dict[str, str],
    ) -> AsyncIterator[str]:
        """Yield raw SSE lines via stdlib ``urllib`` on a worker thread."""
        async for line in stream_urllib(url, body, headers, timeout=self.timeout):
            yield line

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        """Extract content, tool calls, and usage from the raw API response."""
        choice = _first_choice(data)
        message = choice.get("message", {})
        usage = data.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        return LLMResponse(
            content=_extract_content(message.get("content")),
            tool_calls=tuple(_parse_tool_calls(message.get("tool_calls"))),
            finish_reason=str(choice.get("finish_reason", "stop")),
            usage=MappingProxyType(dict(usage)),
            raw=data,
        )


def _response_from_usage_chunk(
    chunk: dict[str, Any], content: str
) -> LLMResponse | None:
    """Build an :class:`LLMResponse` from a chunk carrying a ``usage`` object."""
    usage = extract_usage_payload(chunk)
    if usage is None:
        return None
    return LLMResponse(content=content, usage=usage, raw=chunk)


def _first_choice(data: dict[str, Any]) -> dict[str, Any]:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ProviderError("Provider response did not include any choices")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise ProviderError("Provider choice payload was not an object")
    return choice


def _extract_text_value(text: Any) -> str | None:
    """Return the string value nested inside a ``text`` field, or ``None``."""
    if isinstance(text, str):
        return text
    if isinstance(text, dict):
        value = text.get("value")
        if isinstance(value, str):
            return value
    return None


def _extract_content_item(item: Any) -> str | None:
    """Return the text contribution of a single content-list item, or ``None``."""
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return None
    if item.get("type") in {"text", "output_text"}:
        return _extract_text_value(item.get("text"))
    value = item.get("value")
    if isinstance(value, str):
        return value
    return None


def _extract_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            part = _extract_content_item(item)
            if part is not None:
                parts.append(part)
        return "".join(parts)
    return str(content)


def _parse_tool_calls(raw_tool_calls: Any) -> list[ToolCall]:
    if raw_tool_calls is None:
        return []
    if not isinstance(raw_tool_calls, list):
        raise ProviderError("tool_calls payload was not a list")
    parsed: list[ToolCall] = []
    for raw_tc in raw_tool_calls:
        if not isinstance(raw_tc, dict):
            raise ProviderError("tool_call payload was not an object")
        function = raw_tc.get("function")
        if not isinstance(function, dict):
            raise ProviderError("tool_call.function payload was not an object")
        name = function.get("name")
        if not isinstance(name, str) or not name:
            raise ProviderError("tool_call.function.name was missing")
        arguments = _parse_tool_arguments(function.get("arguments"))
        tool_id = raw_tc.get("id")
        parsed.append(
            ToolCall(
                id=tool_id if isinstance(tool_id, str) else "",
                name=name,
                arguments=arguments,
            )
        )
    return parsed


def _parse_tool_arguments(arguments: Any) -> dict[str, Any]:
    if arguments is None:
        return {}
    if isinstance(arguments, dict):
        return arguments
    if not isinstance(arguments, str):
        raise ProviderError("tool_call arguments must be a dict or JSON string")
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError as exc:
        raise ProviderError(
            f"tool_call arguments were not valid JSON: {_redact_sensitive(arguments)}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ProviderError("tool_call arguments must decode to a JSON object")
    return parsed
