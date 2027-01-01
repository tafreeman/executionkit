"""Tests for streaming support.

Covers the SSE parse helpers, the ``Provider`` urllib and httpx streaming
transports (the httpx transport is exercised end-to-end against an
``httpx.MockTransport`` — no live server required, see Finding EK#2), the
``MockProvider`` stream, the ``checked_stream`` primitive, the ``Kit`` streaming
methods, and the ``stream=True`` guards on aggregating patterns.
"""

from __future__ import annotations

import asyncio
import email.message
import gc
import io
import logging
import unittest.mock
import urllib.error
from typing import TYPE_CHECKING, Any

import pytest

from executionkit import (
    DEFAULT_RETRY,
    BudgetExhaustedError,
    CostTracker,
    FallbackProvider,
    Kit,
    MockProvider,
    ProviderError,
    RateLimitError,
    StreamingPatternResult,
    TokenUsage,
    checked_stream,
    map_reduce,
    structured,
)
from executionkit.engine.messages import user_message
from executionkit.provider import (
    LLMResponse,
    Provider,
    _extract_stream_delta,
    _parse_sse_line,
    _response_from_usage_chunk,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def _drain(stream: AsyncIterator[str]) -> list[str]:
    """Collect every chunk emitted by an async iterator."""
    return [chunk async for chunk in stream]


class _MidStreamFailProvider:
    """Streaming provider that yields a few chunks, then raises mid-stream."""

    def __init__(self, chunks: str, error: Exception) -> None:
        self._chunks = chunks
        self._error = error

    def stream(
        self, messages: Any, *, usage_sink: Any = None, **kwargs: Any
    ) -> AsyncIterator[str]:
        chunks = self._chunks
        error = self._error

        async def _gen() -> AsyncIterator[str]:
            for char in chunks:
                yield char
            raise error

        return _gen()


class _FakeHTTPResponse:
    """Minimal urllib response: a context manager that iterates byte lines."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def __iter__(self) -> Any:
        return iter(self._lines)


# ---------------------------------------------------------------------------
# SSE parse helpers
# ---------------------------------------------------------------------------


def test_parse_sse_line_decodes_data_object() -> None:
    assert _parse_sse_line('data: {"a": 1}') == {"a": 1}


def test_parse_sse_line_skips_done_blanks_and_non_data() -> None:
    assert _parse_sse_line("data: [DONE]") is None
    assert _parse_sse_line("") is None
    assert _parse_sse_line(": keep-alive comment") is None
    assert _parse_sse_line("event: ping") is None


def test_parse_sse_line_rejects_non_json_payload() -> None:
    with pytest.raises(ProviderError):
        _parse_sse_line("data: not-json{")


def test_extract_stream_delta() -> None:
    assert _extract_stream_delta({"choices": [{"delta": {"content": "hi"}}]}) == "hi"
    assert _extract_stream_delta({"choices": []}) is None
    assert _extract_stream_delta({"choices": [{"delta": {}}]}) is None


def test_response_from_usage_chunk() -> None:
    chunk = {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2}}
    response = _response_from_usage_chunk(chunk, "hello")
    assert response is not None
    assert response.content == "hello"
    assert response.input_tokens == 1
    assert response.output_tokens == 2
    assert _response_from_usage_chunk({"choices": []}, "x") is None


# ---------------------------------------------------------------------------
# Provider urllib streaming transport
# ---------------------------------------------------------------------------


def _urllib_provider() -> Provider:
    """A Provider forced onto the stdlib urllib streaming path."""
    provider = Provider(base_url="http://localhost:1234/v1", model="m")
    object.__setattr__(provider, "_use_httpx", False)
    return provider


async def test_provider_stream_urllib_yields_deltas_and_records_usage() -> None:
    provider = _urllib_provider()
    lines = [
        b'data: {"choices":[{"delta":{"content":"He"}}]}\n',
        b'data: {"choices":[{"delta":{"content":"llo"}}]}\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n',
        b"data: [DONE]\n",
    ]
    sink: list[LLMResponse] = []
    with unittest.mock.patch(
        "urllib.request.urlopen", return_value=_FakeHTTPResponse(lines)
    ):
        chunks = await _drain(provider.stream([user_message("hi")], usage_sink=sink))
    assert chunks == ["He", "llo"]
    assert sink[-1].input_tokens == 3
    assert sink[-1].output_tokens == 2
    await provider.aclose()


async def test_provider_stream_preserves_cached_and_reasoning_usage_frames() -> None:
    provider = _urllib_provider()
    lines = [
        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n',
        (
            b'data: {"choices":[],"usage":{"prompt_tokens":1000,'
            b'"completion_tokens":200,'
            b'"prompt_tokens_details":{"cached_tokens":750},'
            b'"completion_tokens_details":{"reasoning_tokens":80}}}\n'
        ),
        b"data: [DONE]\n",
    ]
    sink: list[LLMResponse] = []
    with unittest.mock.patch(
        "urllib.request.urlopen", return_value=_FakeHTTPResponse(lines)
    ):
        chunks = await _drain(provider.stream([user_message("hi")], usage_sink=sink))
    assert chunks == ["ok"]
    assert sink[-1].input_tokens == 1000
    assert sink[-1].output_tokens == 200
    assert sink[-1].cached_input_tokens == 750
    assert sink[-1].cache_write_tokens == 0
    assert sink[-1].reasoning_tokens == 80
    await provider.aclose()


async def test_provider_stream_urllib_classifies_http_error() -> None:
    provider = _urllib_provider()
    http_error = urllib.error.HTTPError(
        "http://localhost:1234/v1/chat/completions",
        429,
        "Too Many Requests",
        email.message.Message(),
        io.BytesIO(b'{"error":{"message":"slow down"}}'),
    )
    with (
        unittest.mock.patch("urllib.request.urlopen", side_effect=http_error),
        pytest.raises(RateLimitError),
    ):
        await _drain(provider.stream([user_message("hi")]))
    await provider.aclose()


# ---------------------------------------------------------------------------
# Provider httpx streaming transport (SSE) — Finding EK#2
#
# httpx is the DEFAULT active transport whenever it is importable (including
# in this repo's own CI, since it is a `dev` extra installed alongside
# pytest/mypy/ruff), so `_stream_httpx` is live code, not a live-server-only
# path. These tests exercise it end-to-end via `httpx.MockTransport` — no
# network or live server required.
#
# RESOLVED (was flagged as two OPEN QUESTIONs; a verified research pass
# against httpx's own test suite / httpx-sse fixtures resolved both):
#
# 1. The 429/5xx tests below correctly exercise a *status-level* error
#    (detected when the streaming response's headers arrive, before any SSE
#    line is read) — a server cannot swap its status code after it starts
#    sending a 200 body, so there is no code path where good SSE chunks are
#    yielded and *then* an error status arrives.
# 2. Connections DO drop mid-body, though — that is a transport-level
#    ``httpx.ReadError`` raised while *iterating an already-200 body*, not a
#    status-code change. `test_provider_stream_httpx_read_error_raises_...`
#    below pins that case: a custom ``httpx.AsyncByteStream`` (the
#    httpx-sse/httpx test-suite fixture pattern — see
#    ``test_cancellation_during_stream`` in httpx's own tests) yields one good
#    chunk then raises ``httpx.ReadError`` from inside ``__aiter__``. Verified
#    against the installed httpx source that ``ReadError`` subclasses
#    ``TransportError``, so `_stream_httpx`'s existing
#    ``except _httpx.TransportError`` clause catches it and re-raises
#    ``ProviderError`` — no silent-truncation bug was found, so the test pins
#    passing (not xfail'd) behavior.
#
# `test_provider_stream_httpx_reassembles_event_split_across_chunk` below
# resolves the other flagged limitation (the materialized-body tests could not
# exercise TCP-level chunk-boundary splitting of a single ``data:`` line): it
# builds a real chunked stream via a custom ``httpx.AsyncByteStream`` (verified
# against installed httpx source: ``_decoders.py::LineDecoder`` buffers a
# split line across ``ByteChunker``/``TextChunker`` pass-through calls and
# reassembles it once the terminator arrives), so `_stream_httpx`'s line
# buffering across real chunk boundaries is now exercised, not assumed.
# ---------------------------------------------------------------------------


def _httpx_stream_provider(handler: Any) -> Provider:
    """A Provider forced onto the httpx SSE streaming transport, answered by
    an ``httpx.MockTransport`` running *handler* for every request.
    """
    import httpx

    provider = Provider(base_url="http://localhost:1234/v1", model="m")
    object.__setattr__(provider, "_use_httpx", True)
    object.__setattr__(
        provider,
        "_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return provider


async def test_provider_stream_httpx_yields_deltas_and_records_usage() -> None:
    """Successful end-to-end SSE stream over the httpx transport."""
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    sse_body = (
        b'data: {"choices":[{"delta":{"content":"He"}}]}\n'
        b'data: {"choices":[{"delta":{"content":"llo"}}]}\n'
        b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2}}\n'
        b"data: [DONE]\n"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_body)

    provider = _httpx_stream_provider(_handler)
    sink: list[LLMResponse] = []
    chunks = await _drain(provider.stream([user_message("hi")], usage_sink=sink))

    assert chunks == ["He", "llo"]
    assert sink[-1].input_tokens == 3
    assert sink[-1].output_tokens == 2
    await provider.aclose()


async def test_provider_stream_httpx_429_raises_rate_limit_error() -> None:
    """A 429 status on the SSE response classifies as RateLimitError."""
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            headers={"retry-after": "3"},
            json={"error": {"message": "slow down"}},
        )

    provider = _httpx_stream_provider(_handler)
    with pytest.raises(RateLimitError) as exc_info:
        await _drain(provider.stream([user_message("hi")]))
    assert exc_info.value.retry_after == 3.0
    await provider.aclose()


async def test_provider_stream_httpx_500_raises_provider_error() -> None:
    """A 5xx status on the SSE response classifies as ProviderError."""
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": {"message": "boom"}})

    provider = _httpx_stream_provider(_handler)
    with pytest.raises(ProviderError, match="boom"):
        await _drain(provider.stream([user_message("hi")]))
    await provider.aclose()


async def test_provider_stream_httpx_transport_error_raises_provider_error() -> None:
    """A transport-level failure opening the SSE stream is redacted and
    re-raised as ProviderError (not left as a raw httpx exception)."""
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    provider = _httpx_stream_provider(_handler)
    with pytest.raises(ProviderError, match="Transport failure"):
        await _drain(provider.stream([user_message("hi")]))
    await provider.aclose()


async def test_provider_stream_httpx_reassembles_event_split_across_chunk() -> None:
    """A single SSE ``data:`` line delivered across two network-level byte
    chunks (the classic SSE client bug) must still parse into exactly one
    complete delta.

    Follow-up to the chunk-boundary OPEN QUESTION above: verified against the
    installed httpx 0.28.1 source (``_decoders.py::LineDecoder``,
    ``_client.py::BoundAsyncStream``) — a custom ``httpx.AsyncByteStream``
    (the httpx-sse fixture pattern) yields raw chunks unmerged all the way
    through ``aiter_raw`` -> ``aiter_bytes`` (``ByteChunker`` is a pass-through
    at the default ``chunk_size=None``) -> ``aiter_text`` -> ``aiter_lines``;
    ``LineDecoder.decode()`` buffers an incomplete line across calls and
    reassembles it once the terminating ``\\n`` arrives in a later chunk. This
    test pins that ``_stream_httpx`` correctly relies on that reassembly.
    """
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    class _ChunkedSSEBody(httpx.AsyncByteStream):
        """Yields raw bytes as separate, unmerged network-style chunks."""

        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in self._chunks:
                yield chunk

    # The "data: ..." line is split mid-JSON across two chunks — exactly the
    # shape a TCP read can produce on a real connection.
    split_chunks = [
        b'data: {"choices": [{"delta"',
        b': {"content": "hello"}}]}\n',
        b'data: {"choices": [], "usage": '
        b'{"prompt_tokens": 1, "completion_tokens": 1}}\n',
        b"data: [DONE]\n",
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        # Fresh Response/body per call — an AsyncByteStream generator is
        # one-shot and would raise StreamConsumed if the transport retried.
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ChunkedSSEBody(split_chunks),
        )

    provider = _httpx_stream_provider(_handler)
    sink: list[LLMResponse] = []
    chunks = await _drain(provider.stream([user_message("hi")], usage_sink=sink))

    # The split line must reassemble into exactly one complete delta — not
    # two malformed fragments and not a JSON parse error.
    assert chunks == ["hello"]
    assert sink[-1].input_tokens == 1
    assert sink[-1].output_tokens == 1
    await provider.aclose()


async def test_provider_stream_httpx_read_error_raises_provider_error() -> None:
    """A connection drop mid-body — after some good SSE lines were already
    delivered — must surface as ProviderError, not hang or silently truncate.

    Mirrors httpx's own ``test_cancellation_during_stream`` pattern: the
    ``AsyncByteStream`` yields one good chunk, then raises ``httpx.ReadError``
    from inside ``__aiter__`` to simulate a reset connection. Verified against
    the installed httpx source: ``ReadError`` subclasses ``NetworkError`` ->
    ``TransportError`` (``_exceptions.py``), so it is caught by
    ``_stream_httpx``'s existing ``except _httpx.TransportError`` clause —
    this pins that EK's intended contract is "surface the failure", not
    truncate silently; no truncation bug was found, so no xfail is needed.
    """
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    class _DroppedConnectionBody(httpx.AsyncByteStream):
        """Yields one good SSE line, then raises as if the connection reset."""

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"He"}}]}\n'
            raise httpx.ReadError("connection reset")

    def _handler(request: httpx.Request) -> httpx.Response:
        # Fresh Response/body per call — the generator body is one-shot.
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_DroppedConnectionBody(),
        )

    provider = _httpx_stream_provider(_handler)
    collected: list[str] = []
    with pytest.raises(ProviderError, match="Transport failure"):
        async for chunk in provider.stream([user_message("hi")]):
            collected.append(chunk)

    # The good delta delivered before the drop must not be hidden — the
    # failure is surfaced, not swallowed into a silently-truncated stream.
    assert collected == ["He"]
    await provider.aclose()


# ---------------------------------------------------------------------------
# MockProvider streaming
# ---------------------------------------------------------------------------


async def test_mock_provider_stream_yields_all_characters() -> None:
    provider = MockProvider(responses=["héllo"])
    chunks = await _drain(provider.stream([user_message("x")]))
    assert chunks == list("héllo")


async def test_mock_provider_stream_synthesizes_usage() -> None:
    provider = MockProvider(responses=["one two three"])
    sink: list[LLMResponse] = []
    await _drain(provider.stream([user_message("x")], usage_sink=sink))
    assert sink[-1].output_tokens == 3  # one whitespace-delimited token per word


# ---------------------------------------------------------------------------
# checked_stream
# ---------------------------------------------------------------------------


async def test_token_usage_available_after_drain() -> None:
    provider = MockProvider(responses=["hello world from the stream"])
    tracker = CostTracker()
    result = await checked_stream(provider, [user_message("x")], tracker, None, None)
    assert isinstance(result, StreamingPatternResult)
    await _drain(result.text_stream)
    assert result.cost.output_tokens > 0
    assert result.cost.llm_calls == 1


async def test_stream_budget_enforced_before_first_token() -> None:
    # In ExecutionKit a budget field of 0 means "unlimited", so exhaustion is
    # modelled with a tracker already at the call limit rather than budget=0.
    provider = MockProvider(responses=["hello"])
    tracker = CostTracker()
    tracker.reserve_call()  # tracker now reports 1 call
    budget = TokenUsage(llm_calls=1)  # already at the call limit
    with pytest.raises(BudgetExhaustedError):
        await checked_stream(provider, [user_message("x")], tracker, budget, None)
    assert provider.call_count == 0  # provider.stream() never invoked


async def test_stream_call_count_incremented_before_await() -> None:
    provider = MockProvider(responses=["hello"])
    tracker = CostTracker()
    result = await checked_stream(provider, [user_message("x")], tracker, None, None)
    # reserve_call() ran eagerly inside checked_stream, before any token is
    # awaited from the provider stream.
    assert tracker.call_count == 1
    # Token usage is only recorded after the stream drains.
    assert tracker.to_usage().output_tokens == 0
    await _drain(result.text_stream)
    assert tracker.to_usage().output_tokens > 0


async def test_stream_trace_events_fire_correctly() -> None:
    provider = MockProvider(responses=["hi"])
    tracker = CostTracker()
    events: list[str] = []

    async def trace(event: Any) -> None:
        events.append(event.kind)

    result = await checked_stream(
        provider, [user_message("x")], tracker, None, None, trace
    )
    assert events == ["llm_call_start"]  # fired before any token is yielded
    await _drain(result.text_stream)
    assert events == ["llm_call_start", "llm_call_end"]


async def test_stream_error_mid_stream_raises_provider_error() -> None:
    provider = _MidStreamFailProvider("abc", ProviderError("boom"))
    tracker = CostTracker()
    events: list[str] = []

    async def trace(event: Any) -> None:
        events.append(event.kind)

    result = await checked_stream(
        provider, [user_message("x")], tracker, None, None, trace
    )
    collected: list[str] = []
    with pytest.raises(ProviderError):
        async for chunk in result.text_stream:
            collected.append(chunk)
    assert collected == ["a", "b", "c"]
    assert events == ["llm_call_start", "llm_call_error"]


async def test_stream_retry_config_ignored_with_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = MockProvider(responses=["hello"])
    tracker = CostTracker()
    with caplog.at_level(logging.WARNING):
        result = await checked_stream(
            provider, [user_message("x")], tracker, None, DEFAULT_RETRY
        )
        await _drain(result.text_stream)
    assert any("retry is not supported" in r.getMessage() for r in caplog.records)
    assert provider.call_count == 1  # single attempt, no retry


# ---------------------------------------------------------------------------
# Aggregating patterns reject stream=True
# ---------------------------------------------------------------------------


async def test_structured_stream_true_requires_streaming_provider() -> None:
    class _NonStreamingProvider:
        async def complete(self, messages: Any, **kwargs: Any) -> LLMResponse:
            return LLMResponse(content='{"x": 1}')

    with pytest.raises(TypeError, match="StreamingProvider"):
        await structured(_NonStreamingProvider(), "p", stream=True)  # type: ignore[arg-type]

    provider = MockProvider(responses=['{"x": 1}'])
    result = await structured(provider, "p", stream=True)
    assert isinstance(result, StreamingPatternResult)
    events = [ev async for ev in result.structured_stream]
    assert events[-1].is_final is True
    assert events[-1].value == {"x": 1}


async def test_map_reduce_raises_on_stream_true() -> None:
    provider = MockProvider(responses=["x"])
    with pytest.raises(ValueError, match="stream=True is not supported"):
        await map_reduce(
            provider,
            ["a"],
            map_prompt_template="{item}",
            reduce_prompt_template="{mapped_outputs}",
            stream=True,
        )


# ---------------------------------------------------------------------------
# Kit streaming methods
# ---------------------------------------------------------------------------


async def test_kit_stream_react_loop_returns_streaming_result() -> None:
    kit = Kit(MockProvider(responses=["streamed answer"]))
    result = await kit.stream_react_loop("question")
    assert isinstance(result, StreamingPatternResult)
    chunks = await _drain(result.text_stream)
    assert "".join(chunks) == "streamed answer"
    assert kit.usage.llm_calls == 1  # folded into Kit usage on drain


async def test_kit_stream_consensus_returns_streaming_result() -> None:
    kit = Kit(MockProvider(responses=["voted answer"]))
    result = await kit.stream_consensus("question")
    chunks = await _drain(result.text_stream)
    assert "".join(chunks) == "voted answer"
    assert result.cost.output_tokens > 0


async def test_kit_stream_rejects_non_streaming_provider() -> None:
    class _Blocking:
        async def complete(self, messages: Any, **kwargs: Any) -> LLMResponse:
            return LLMResponse(content="")

    kit = Kit(_Blocking())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="StreamingProvider"):
        await kit.stream_consensus("question")


# ---------------------------------------------------------------------------
# SSE tool-call & finish_reason reassembly
# ---------------------------------------------------------------------------


async def test_provider_stream_urllib_reassembles_multi_index_tool_calls() -> None:
    """Multi-chunk, multi-index delta.tool_calls and finish_reason reassemble."""
    provider = _urllib_provider()
    lines = [
        b'data: {"choices":[{"delta":{"content":"Let me check. "}}]}\n',
        (
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1",'
            b'"type":"function","function":{"name":"get_","arguments":"{\\"city\\":"}}'
            b"]}}]}\n"
        ),
        (
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":1,"id":"call_2",'
            b'"type":"function","function":{"name":"get_time",'
            b'"arguments":"{\\"tz\\":\\"UTC\\"}"}}]}}]}\n'
        ),
        (
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"function":{"name":"weather","arguments":"\\"NYC\\"}"}}]}}]}\n'
        ),
        b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":9}}\n',
        b"data: [DONE]\n",
    ]
    sink: list[LLMResponse] = []
    with unittest.mock.patch(
        "urllib.request.urlopen", return_value=_FakeHTTPResponse(lines)
    ):
        chunks = await _drain(
            provider.stream(
                [user_message("weather and time?")],
                tools=[{"type": "function", "function": {"name": "get_weather"}}],
                usage_sink=sink,
            )
        )
    assert chunks == ["Let me check. "]
    assert len(sink) == 1
    resp = sink[0]
    assert resp.content == "Let me check. "
    assert resp.finish_reason == "tool_calls"
    assert resp.input_tokens == 12
    assert resp.output_tokens == 9
    assert len(resp.tool_calls) == 2
    assert resp.tool_calls[0].id == "call_1"
    assert resp.tool_calls[0].name == "get_weather"
    assert dict(resp.tool_calls[0].arguments) == {"city": "NYC"}
    assert resp.tool_calls[1].id == "call_2"
    assert resp.tool_calls[1].name == "get_time"
    assert dict(resp.tool_calls[1].arguments) == {"tz": "UTC"}
    await provider.aclose()


@pytest.mark.parametrize(
    "bad_args",
    [
        '{"city": "NYC"',  # truncated / malformed JSON
        "[1, 2, 3]",  # valid JSON but not an object
        '"just-a-string"',  # JSON string, not an object
    ],
)
async def test_provider_stream_malformed_or_non_object_tool_json_raises(
    bad_args: str,
) -> None:
    """Malformed or non-object streamed tool-call JSON raises ProviderError."""
    import json

    provider = _urllib_provider()
    frame = json.dumps(
        {
            "choices": [
                {
                    "delta": {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_bad",
                                "function": {"name": "search", "arguments": bad_args},
                            }
                        ]
                    },
                    "finish_reason": "tool_calls",
                }
            ]
        }
    ).encode()
    lines = [b"data: " + frame + b"\n", b"data: [DONE]\n"]
    with (
        unittest.mock.patch(
            "urllib.request.urlopen", return_value=_FakeHTTPResponse(lines)
        ),
        pytest.raises(ProviderError),
    ):
        await _drain(provider.stream([user_message("hi")]))
    await provider.aclose()


async def test_provider_stream_invalid_tool_delta_structure_raises() -> None:
    provider = _urllib_provider()
    lines = [
        (
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":-1,'
            b'"id":"c1","function":{"name":"f"}}]}}]}\n'
        ),
        b"data: [DONE]\n",
    ]
    with (
        unittest.mock.patch(
            "urllib.request.urlopen", return_value=_FakeHTTPResponse(lines)
        ),
        pytest.raises(ProviderError, match="index"),
    ):
        await _drain(provider.stream([user_message("hi")]))
    await provider.aclose()


async def test_mock_provider_stream_preserves_tool_calls_and_finish_reason() -> None:
    from executionkit import ToolCall

    tc = ToolCall(id="tc_1", name="lookup", arguments={"q": "x"})
    provider = MockProvider(
        responses=[
            LLMResponse(
                content="",
                tool_calls=(tc,),
                finish_reason="tool_calls",
                raw={"id": "raw_1"},
            )
        ]
    )
    sink: list[LLMResponse] = []
    chunks = await _drain(provider.stream([user_message("hi")], usage_sink=sink))
    assert chunks == []
    assert len(sink) == 1
    assert sink[0].tool_calls == (tc,)
    assert sink[0].finish_reason == "tool_calls"
    assert sink[0].raw == {"id": "raw_1"}
    assert sink[0].output_tokens >= 1


# ---------------------------------------------------------------------------
# Typed stream events & StreamingPatternResult single-consumer semantics
# ---------------------------------------------------------------------------


async def test_stream_events_and_result_are_frozen_and_slotted() -> None:
    from dataclasses import FrozenInstanceError

    from executionkit import (
        RoundCompleteEvent,
        TerminationReason,
        TextDeltaEvent,
        ToolCall,
        ToolCallEvent,
        ToolResultEvent,
    )

    ev_text = TextDeltaEvent(delta="hi", round=1)
    ev_call = ToolCallEvent(
        tool_call=ToolCall(id="c1", name="add", arguments={"a": 1}), round=1
    )
    ev_res = ToolResultEvent(tool_call_id="c1", tool_name="add", content="2", round=1)
    ev_done = RoundCompleteEvent(
        round=1,
        finish_reason="stop",
        has_tool_calls=False,
        cost=TokenUsage(1, 2, 1),
        termination_reason=TerminationReason.NATURAL,
    )
    for ev in (ev_text, ev_call, ev_res, ev_done):
        assert not hasattr(ev, "__dict__")
        with pytest.raises(FrozenInstanceError):
            ev.round = 99  # type: ignore[misc]

    async def _gen() -> AsyncIterator[str]:
        yield "ok"

    res = StreamingPatternResult(text_stream=_gen())
    assert not hasattr(res, "__dict__")
    with pytest.raises(FrozenInstanceError):
        res.metadata = {}  # type: ignore[misc]
    assert await _drain(res.text_stream) == ["ok"]


async def test_streaming_pattern_result_enforces_single_consumer() -> None:
    async def _gen() -> AsyncIterator[str]:
        yield "a"
        yield "b"

    # 1. Consuming text_stream blocks event_stream
    res1 = StreamingPatternResult(text_stream=_gen())
    assert await _drain(res1.text_stream) == ["a", "b"]
    with pytest.raises(RuntimeError, match="already been claimed"):
        async for _ in res1.event_stream:
            pass
    # Re-iterating exhausted text_stream also raises
    with pytest.raises(RuntimeError, match="already been exhausted"):
        async for _ in res1.text_stream:
            pass

    # 2. Consuming event_stream blocks text_stream
    res2 = StreamingPatternResult(text_stream=_gen())
    events = [ev async for ev in res2.event_stream]
    assert len(events) == 3  # 2 TextDeltaEvents + 1 RoundCompleteEvent
    with pytest.raises(RuntimeError, match="already been claimed"):
        async for _ in res2.text_stream:
            pass

    # 3. Interleaving anext across both views raises immediately
    res3 = StreamingPatternResult(text_stream=_gen())
    assert await anext(res3.text_stream) == "a"
    with pytest.raises(RuntimeError, match="already been claimed"):
        await anext(res3.event_stream)
    # Continuing the same owner still works
    assert await _drain(res3.text_stream) == ["b"]

    # 4. Constructor rejects neither or both streams
    with pytest.raises(ValueError, match="requires either"):
        StreamingPatternResult()
    with pytest.raises(ValueError, match="not both"):
        StreamingPatternResult(text_stream=_gen(), event_stream=res2.event_stream)


# ---------------------------------------------------------------------------
# Multi-round streaming ReAct loop (stream_react_loop & Kit.stream_react_loop)
# ---------------------------------------------------------------------------


async def test_kit_stream_react_loop_multi_round_events_and_usage() -> None:
    """Multi-round Kit.stream_react_loop emits ordered typed events and tracks usage."""
    from types import MappingProxyType

    from executionkit import (
        RoundCompleteEvent,
        TerminationReason,
        TextDeltaEvent,
        ToolCall,
        ToolCallEvent,
        ToolResultEvent,
        tool,
    )

    @tool
    def add(a: int, b: int) -> str:
        """Add two integers."""
        return str(a + b)

    provider = MockProvider(
        responses=[
            LLMResponse(
                content="Calc:",
                tool_calls=(ToolCall(id="c1", name="add", arguments={"a": 2, "b": 3}),),
                finish_reason="tool_calls",
                usage=MappingProxyType({"prompt_tokens": 10, "completion_tokens": 5}),
            ),
            LLMResponse(
                content="5!",
                finish_reason="stop",
                usage=MappingProxyType({"prompt_tokens": 20, "completion_tokens": 4}),
            ),
        ]
    )
    kit = Kit(provider)
    result = await kit.stream_react_loop("What is 2+3?", [add])
    events = [ev async for ev in result.event_stream]

    # Round 1: text deltas -> tool call -> tool result -> round complete
    r1_text = [
        ev.delta for ev in events if isinstance(ev, TextDeltaEvent) and ev.round == 1
    ]
    r2_text = [
        ev.delta for ev in events if isinstance(ev, TextDeltaEvent) and ev.round == 2
    ]
    assert "".join(r1_text) == "Calc:"
    assert "".join(r2_text) == "5!"

    non_text = [ev for ev in events if not isinstance(ev, TextDeltaEvent)]
    assert len(non_text) == 4
    assert isinstance(non_text[0], ToolCallEvent)
    assert non_text[0].round == 1
    assert non_text[0].tool_call.name == "add"
    assert dict(non_text[0].tool_call.arguments) == {"a": 2, "b": 3}

    assert isinstance(non_text[1], ToolResultEvent)
    assert non_text[1].round == 1
    assert non_text[1].tool_call_id == "c1"
    assert non_text[1].tool_name == "add"
    assert non_text[1].content == "5"
    assert non_text[1].blocked is False
    assert non_text[1].rejected is False

    assert isinstance(non_text[2], RoundCompleteEvent)
    assert non_text[2].round == 1
    assert non_text[2].finish_reason == "tool_calls"
    assert non_text[2].has_tool_calls is True
    assert non_text[2].termination_reason is None
    assert non_text[2].cost == TokenUsage(input_tokens=10, output_tokens=5, llm_calls=1)

    assert isinstance(non_text[3], RoundCompleteEvent)
    assert non_text[3].round == 2
    assert non_text[3].finish_reason == "stop"
    assert non_text[3].has_tool_calls is False
    assert non_text[3].termination_reason == TerminationReason.NATURAL
    assert non_text[3].cost == TokenUsage(input_tokens=30, output_tokens=9, llm_calls=2)

    assert result.cost == TokenUsage(input_tokens=30, output_tokens=9, llm_calls=2)
    assert kit.usage == TokenUsage(input_tokens=30, output_tokens=9, llm_calls=2)
    assert result.metadata["rounds"] == 2
    assert result.metadata["tool_calls_made"] == 1
    assert result.metadata["termination_reason"] == TerminationReason.NATURAL


async def test_kit_stream_react_loop_text_stream_backwards_compat() -> None:
    """Iterating text_stream runs tools underneath and streams all rounds' text."""
    from types import MappingProxyType

    from executionkit import ToolCall, tool

    called: list[str] = []

    @tool
    def echo(msg: str) -> str:
        """Echo msg."""
        called.append(msg)
        return f"echo:{msg}"

    provider = MockProvider(
        responses=[
            LLMResponse(
                content="Calling ",
                tool_calls=(ToolCall(id="c1", name="echo", arguments={"msg": "hi"}),),
                finish_reason="tool_calls",
                usage=MappingProxyType({"prompt_tokens": 5, "completion_tokens": 3}),
            ),
            LLMResponse(
                content="done.",
                finish_reason="stop",
                usage=MappingProxyType({"prompt_tokens": 8, "completion_tokens": 2}),
            ),
        ]
    )
    kit = Kit(provider)
    result = await kit.stream_react_loop("run echo", [echo])
    text = "".join(await _drain(result.text_stream))

    assert called == ["hi"]
    assert text == "Calling done."
    assert result.cost == TokenUsage(input_tokens=13, output_tokens=5, llm_calls=2)
    assert kit.usage == result.cost


async def test_stream_react_loop_end_to_end_httpx_sse() -> None:
    """End-to-end multi-round streaming ReAct loop over real Provider + httpx SSE."""
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    from executionkit import (
        RoundCompleteEvent,
        TextDeltaEvent,
        ToolCallEvent,
        ToolResultEvent,
        tool,
    )

    @tool
    def double(n: int) -> str:
        """Double an integer."""
        return str(n * 2)

    round_bodies = [
        (
            b'data: {"choices":[{"delta":{"content":"Thinking..."}}]}\n'
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_dbl",'
            b'"type":"function","function":{"name":"double","arguments":"{\\"n\\":"}}'
            b"]}}]}\n"
            b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            b'"function":{"arguments":"21}"}}]}}]}\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":11,"completion_tokens":6}}\n'
            b"data: [DONE]\n"
        ),
        (
            b'data: {"choices":[{"delta":{"content":"Answer is "}}]}\n'
            b'data: {"choices":[{"delta":{"content":"42"}}]}\n'
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":19,"completion_tokens":4}}\n'
            b"data: [DONE]\n"
        ),
    ]
    call_idx = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        body = round_bodies[call_idx]
        call_idx += 1
        return httpx.Response(200, content=body)

    provider = _httpx_stream_provider(_handler)
    kit = Kit(provider)
    result = await kit.stream_react_loop("Double 21", [double])
    events = [ev async for ev in result.event_stream]

    text = "".join(ev.delta for ev in events if isinstance(ev, TextDeltaEvent))
    tool_calls = [ev for ev in events if isinstance(ev, ToolCallEvent)]
    tool_results = [ev for ev in events if isinstance(ev, ToolResultEvent)]
    completions = [ev for ev in events if isinstance(ev, RoundCompleteEvent)]

    assert text == "Thinking...Answer is 42"
    assert len(tool_calls) == 1
    assert tool_calls[0].tool_call.name == "double"
    assert dict(tool_calls[0].tool_call.arguments) == {"n": 21}
    assert len(tool_results) == 1
    assert tool_results[0].content == "42"
    assert len(completions) == 2
    assert kit.usage == TokenUsage(input_tokens=30, output_tokens=10, llm_calls=2)
    await provider.aclose()


async def test_kit_stream_react_loop_approval_gate_and_call_cap() -> None:
    """ApprovalGate blocks denied tools and max_tool_calls_per_round rejects surplus."""
    from executionkit import (
        ApprovalDecision,
        ApprovalGate,
        ApprovalRequest,
        ToolCall,
        ToolResultEvent,
        tool,
    )

    executed: list[str] = []

    @tool
    def danger(action: str) -> str:
        """Dangerous tool."""
        executed.append(action)
        return f"did:{action}"

    def _callback(req: ApprovalRequest) -> ApprovalDecision:
        if req.metadata["arguments"].get("action") == "drop":
            return ApprovalDecision(approved=False, reason="forbidden")
        return ApprovalDecision(approved=True)

    provider = MockProvider(
        responses=[
            LLMResponse(
                content="",
                tool_calls=(
                    ToolCall(id="c1", name="danger", arguments={"action": "drop"}),
                    ToolCall(id="c2", name="danger", arguments={"action": "safe"}),
                    ToolCall(id="c3", name="danger", arguments={"action": "extra"}),
                ),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="Done"),
        ]
    )
    kit = Kit(provider)
    result = await kit.stream_react_loop(
        "do actions",
        [danger],
        approval_gate=ApprovalGate(_callback),
        max_tool_calls_per_round=2,
    )
    tool_results = [
        ev async for ev in result.event_stream if isinstance(ev, ToolResultEvent)
    ]
    assert executed == ["safe"]
    assert len(tool_results) == 3
    assert tool_results[0].tool_call_id == "c1"
    assert tool_results[0].blocked is True
    assert tool_results[0].rejected is False
    assert "forbidden" in tool_results[0].content

    assert tool_results[1].tool_call_id == "c2"
    assert tool_results[1].blocked is False
    assert tool_results[1].content == "did:safe"

    assert tool_results[2].tool_call_id == "c3"
    assert tool_results[2].rejected is True
    assert result.metadata["rejected_tool_calls"] == 1


async def test_kit_stream_react_loop_max_rounds_and_max_cost_and_early_abort() -> None:
    """Usage is accurately tracked on max_rounds, max_cost, and early break."""
    from types import MappingProxyType

    from executionkit import (
        MaxIterationsError,
        TerminationReason,
        ToolCall,
        ToolResultEvent,
        tool,
    )

    @tool
    def ping() -> str:
        """Ping."""
        return "pong"

    tool_resp = LLMResponse(
        content="step",
        tool_calls=(ToolCall(id="c1", name="ping", arguments={}),),
        finish_reason="tool_calls",
        usage=MappingProxyType({"prompt_tokens": 10, "completion_tokens": 5}),
    )

    # 1. max_rounds exhaustion
    kit_rounds = Kit(MockProvider(responses=[tool_resp]))
    res_rounds = await kit_rounds.stream_react_loop("loop", [ping], max_rounds=2)
    with pytest.raises(MaxIterationsError) as exc_info:
        async for _ in res_rounds.event_stream:
            pass
    assert exc_info.value.cost == TokenUsage(
        input_tokens=20, output_tokens=10, llm_calls=2
    )
    assert exc_info.value.metadata["termination_reason"] == (
        TerminationReason.MAX_ITERATIONS
    )
    assert res_rounds.cost == TokenUsage(input_tokens=20, output_tokens=10, llm_calls=2)
    assert kit_rounds.usage == res_rounds.cost

    # 2. max_cost exhaustion on round 2
    kit_cost = Kit(MockProvider(responses=[tool_resp, LLMResponse(content="never")]))
    res_cost = await kit_cost.stream_react_loop(
        "budget",
        [ping],
        max_cost=TokenUsage(llm_calls=1),
    )
    with pytest.raises(BudgetExhaustedError) as budget_exc:
        async for _ in res_cost.event_stream:
            pass
    assert budget_exc.value.cost == TokenUsage(
        input_tokens=10, output_tokens=5, llm_calls=1
    )
    assert res_cost.cost == TokenUsage(input_tokens=10, output_tokens=5, llm_calls=1)
    assert kit_cost.usage == res_cost.cost

    # 3. Early break without explicit aclose() still folds round 1 spend
    kit_abort = Kit(MockProvider(responses=[tool_resp, LLMResponse(content="later")]))
    res_abort = await kit_abort.stream_react_loop("abort", [ping])
    async for ev in res_abort.event_stream:
        if isinstance(ev, ToolResultEvent):
            break
    assert res_abort.cost == TokenUsage(input_tokens=10, output_tokens=5, llm_calls=1)
    assert kit_abort.usage == TokenUsage(input_tokens=10, output_tokens=5, llm_calls=1)


async def test_kit_stream_react_loop_provider_capability_checks() -> None:
    """ToolCallingProvider enforced with tools; StreamingProvider always enforced."""
    from executionkit import tool

    @tool
    def noop() -> str:
        """No-op."""
        return "ok"

    class _StreamOnlyProvider:
        supports_tools: bool = False

        async def complete(self, messages: Any, **kwargs: Any) -> LLMResponse:
            return LLMResponse(content="ok")

        def stream(
            self, messages: Any, *, usage_sink: Any = None, **kwargs: Any
        ) -> AsyncIterator[str]:
            async def _gen() -> AsyncIterator[str]:
                yield "ok"
                if usage_sink is not None:
                    usage_sink.append(LLMResponse(content="ok"))

            return _gen()

    kit = Kit(_StreamOnlyProvider())  # type: ignore[arg-type]
    # Without tools: allowed
    res = await kit.stream_react_loop("hello")
    assert "".join(await _drain(res.text_stream)) == "ok"

    # With tools: rejected with TypeError
    with pytest.raises(TypeError, match="ToolCallingProvider"):
        await kit.stream_react_loop("hello", [noop])

    # Mid-stream retry kwarg rejected
    kit_ok = Kit(MockProvider(responses=["hi"]))
    with pytest.raises(TypeError, match="retry"):
        await kit_ok.stream_react_loop("hello", retry=DEFAULT_RETRY)


async def test_stream_react_loop_trimming_summarizer_and_checkpoint() -> None:
    """stream_react_loop honours max_history_messages, summarizer, and on_checkpoint."""
    from executionkit import ToolCall, stream_react_loop, tool

    @tool
    def step(n: int) -> str:
        """Step."""
        return f"s{n}"

    checkpoints: list[tuple[int, dict[str, Any]]] = []
    summarizer_calls: list[int] = []

    async def _summarize(dropped: Any) -> tuple[str, TokenUsage]:
        summarizer_calls.append(len(dropped))
        return "earlier steps", TokenUsage(input_tokens=3, output_tokens=2, llm_calls=1)

    provider = MockProvider(
        responses=[
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c1", name="step", arguments={"n": 1}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(
                content="",
                tool_calls=(ToolCall(id="c2", name="step", arguments={"n": 2}),),
                finish_reason="tool_calls",
            ),
            LLMResponse(content="finished"),
        ]
    )
    result = await stream_react_loop(
        provider,
        "go",
        [step],
        max_history_messages=3,
        summarizer=_summarize,
        on_checkpoint=lambda idx, state: checkpoints.append((idx, state)),
    )
    text = "".join(await _drain(result.text_stream))
    assert text == "finished"
    assert len(checkpoints) == 2
    assert checkpoints[0][0] == 0
    assert checkpoints[1][0] == 1
    assert summarizer_calls  # trimming triggered summarizer on round 3
    assert result.metadata["messages_trimmed"] >= 1
    assert result.metadata["summarized"] >= 1
    assert result.cost.input_tokens >= 3


# ---------------------------------------------------------------------------
# Leaving a stream early
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("view", ["text_stream", "event_stream"])
async def test_closing_a_stream_early_closes_its_source(
    view: str,
) -> None:
    closed: list[bool] = []

    async def _source() -> AsyncIterator[str]:
        try:
            yield "a"
            yield "b"
        finally:
            closed.append(True)

    direct = getattr(StreamingPatternResult(text_stream=_source()), view)
    await anext(direct)
    await direct.aclose()
    assert closed == [True]

    kit = Kit(MockProvider(["ab"]))
    stream = getattr(await kit.stream_react_loop("hi"), view)
    await anext(stream)
    await stream.aclose()
    assert await anext(stream, "ended") == "ended"
    assert kit.usage.llm_calls == 1


async def test_leaving_a_fallback_stream_early_raises_nothing_in_the_background() -> (
    None
):
    errors: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda _loop, context: errors.append(context)
    )

    async def _read_one() -> None:
        provider = FallbackProvider([MockProvider(["hello"]), MockProvider(["x"])])
        async for _ in provider.stream([user_message("hi")]):
            break

    await _read_one()
    gc.collect()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gc.collect()
    assert errors == []
