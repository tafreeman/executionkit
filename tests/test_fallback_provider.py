"""Tests for FallbackProvider and Router runtime failover."""

from __future__ import annotations

import asyncio
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pytest

from executionkit import (
    FallbackProvider,
    Kit,
    LLMProvider,
    LLMResponse,
    MockProvider,
    PermanentError,
    ProviderError,
    RateLimitError,
    RetryConfig,
    Router,
    RouteRule,
    Step,
    StreamingProvider,
    Workflow,
    consensus,
    pipe,
    tool,
)
from executionkit.engine.retry import with_retry
from executionkit.patterns.base import checked_complete, checked_stream
from executionkit.protocols import _provider_supports_tools
from executionkit.routing import _extract_prompt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence


class _MinimalProvider:
    """Provider implementing only LLMProvider (no tools, no streaming)."""

    def __init__(
        self,
        response: str = "minimal",
        *,
        exception: BaseException | None = None,
    ) -> None:
        self.response = response
        self.exception = exception
        self.calls: int = 0

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self.calls += 1
        if self.exception is not None:
            raise self.exception
        return LLMResponse(content=self.response)


class _FalseToolsProvider(_MinimalProvider):
    """Provider that explicitly advertises supports_tools = False."""

    supports_tools: bool = False


class _ScriptedStreamProvider:
    """Provider whose stream() can fail before or after yielding chunks."""

    supports_tools: bool = True

    def __init__(
        self,
        *,
        chunks: Sequence[str] = (),
        error_before_first: BaseException | None = None,
        error_on_stream_call: BaseException | None = None,
        error_after_chunks: BaseException | None = None,
        pollute_sink_before_error: bool = False,
        usage: dict[str, int] | None = None,
    ) -> None:
        self.chunks = tuple(chunks)
        self.error_before_first = error_before_first
        self.error_on_stream_call = error_on_stream_call
        self.error_after_chunks = error_after_chunks
        self.pollute_sink_before_error = pollute_sink_before_error
        self.usage = usage or {"prompt_tokens": 5, "completion_tokens": 7}
        self.calls: int = 0

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self.calls += 1
        if self.error_before_first is not None:
            raise self.error_before_first
        return LLMResponse(content="".join(self.chunks))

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
        self.calls += 1
        if self.error_on_stream_call is not None:
            raise self.error_on_stream_call
        return self._iter(usage_sink)

    async def _iter(self, usage_sink: list[LLMResponse] | None) -> AsyncIterator[str]:
        if self.error_before_first is not None:
            if self.pollute_sink_before_error and usage_sink is not None:
                usage_sink.append(LLMResponse(content="stale"))
            raise self.error_before_first
        for chunk in self.chunks:
            yield chunk
        if self.error_after_chunks is not None:
            raise self.error_after_chunks
        if usage_sink is not None:
            usage_sink.append(
                LLMResponse(
                    content="".join(self.chunks),
                    usage=MappingProxyType(dict(self.usage)),
                )
            )


class _FlakyProvider:
    """Provider that fails N times then succeeds."""

    supports_tools: bool = True

    def __init__(self, failures: Sequence[BaseException], response: str = "ok") -> None:
        self._failures = list(failures)
        self._response = response
        self.calls = 0

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self.calls += 1
        if self._failures:
            raise self._failures.pop(0)
        return LLMResponse(content=self._response)


# ---------------------------------------------------------------------------
# FallbackProvider construction and protocols
# ---------------------------------------------------------------------------


def test_fallback_provider_requires_non_empty_sequence() -> None:
    with pytest.raises(ValueError, match="at least one provider"):
        FallbackProvider([])


def test_fallback_provider_satisfies_protocols() -> None:
    fb = FallbackProvider(
        [MockProvider(responses=["a"]), MockProvider(responses=["b"])]
    )
    assert isinstance(fb, LLMProvider)
    assert isinstance(fb, StreamingProvider)


def test_fallback_provider_supports_tools_truthfully() -> None:
    p1 = MockProvider(responses=["a"])
    p2 = MockProvider(responses=["b"])
    minimal = _MinimalProvider()
    false_tools = _FalseToolsProvider()

    assert _provider_supports_tools(FallbackProvider([p1, p2])) is True
    assert _provider_supports_tools(FallbackProvider([p1, minimal])) is False
    assert _provider_supports_tools(FallbackProvider([minimal, p1])) is False
    assert _provider_supports_tools(FallbackProvider([p1, false_tools])) is False


# ---------------------------------------------------------------------------
# FallbackProvider.complete()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        RateLimitError("429", retry_after=0.1),
        ProviderError("503 service unavailable"),
    ],
)
async def test_fallback_complete_switches_on_default_failover_errors(
    error: Exception,
) -> None:
    primary = MockProvider(exception=error)
    backup = MockProvider(responses=["from-backup"])
    fb = FallbackProvider([primary, backup])

    response = await fb.complete(
        [{"role": "user", "content": "hi"}],
        temperature=0.2,
        max_tokens=128,
        tools=[{"type": "function", "function": {"name": "ping"}}],
        extra_flag=True,
    )

    assert response.content == "from-backup"
    assert primary.call_count == 1
    assert backup.call_count == 1
    assert backup.last_call is not None
    assert backup.last_call.temperature == 0.2
    assert backup.last_call.max_tokens == 128
    assert backup.last_call.tools == [
        {"type": "function", "function": {"name": "ping"}}
    ]
    assert backup.last_call.kwargs == {"extra_flag": True}


async def test_fallback_complete_priority_order_and_statelessness() -> None:
    first = _FlakyProvider([RateLimitError("429")], response="first-recovered")
    second = MockProvider(exception=ProviderError("502"))
    third = MockProvider(responses=["third"])
    fb = FallbackProvider([first, second, third])

    res1 = await fb.complete([{"role": "user", "content": "call 1"}])
    assert res1.content == "third"
    assert first.calls == 1
    assert second.call_count == 1
    assert third.call_count == 1

    # Stateless: the next call starts from the primary provider again.
    res2 = await fb.complete([{"role": "user", "content": "call 2"}])
    assert res2.content == "first-recovered"
    assert first.calls == 2
    assert second.call_count == 1
    assert third.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        PermanentError("401 unauthorized"),
        asyncio.CancelledError(),
        RuntimeError("unexpected"),
    ],
)
async def test_fallback_complete_propagates_non_failover_errors_immediately(
    error: BaseException,
) -> None:
    primary = _MinimalProvider(exception=error)
    backup = MockProvider(responses=["backup"])
    fb = FallbackProvider([primary, backup])

    with pytest.raises(type(error)):
        await fb.complete([{"role": "user", "content": "hi"}])

    assert primary.calls == 1
    assert backup.call_count == 0


async def test_fallback_complete_raises_last_error_when_all_fail() -> None:
    first = MockProvider(exception=RateLimitError("first-429"))
    second = MockProvider(exception=ProviderError("second-503"))
    fb = FallbackProvider([first, second])

    with pytest.raises(ProviderError, match="second-503"):
        await fb.complete([{"role": "user", "content": "hi"}])

    assert first.call_count == 1
    assert second.call_count == 1


async def test_fallback_complete_custom_failover_on() -> None:
    primary = _MinimalProvider(exception=TimeoutError("timed out"))
    backup = MockProvider(responses=["recovered"])
    fb = FallbackProvider([primary, backup], failover_on=(TimeoutError,))

    response = await fb.complete([{"role": "user", "content": "hi"}])
    assert response.content == "recovered"
    assert primary.calls == 1
    assert backup.call_count == 1

    # RateLimitError is no longer in failover_on, so it propagates immediately.
    primary_rl = MockProvider(exception=RateLimitError("429"))
    backup_rl = MockProvider(responses=["unused"])
    fb_custom = FallbackProvider([primary_rl, backup_rl], failover_on=(TimeoutError,))
    with pytest.raises(RateLimitError):
        await fb_custom.complete([{"role": "user", "content": "hi"}])
    assert backup_rl.call_count == 0


# ---------------------------------------------------------------------------
# FallbackProvider.stream()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        RateLimitError("429"),
        ProviderError("503"),
    ],
)
async def test_fallback_stream_fails_over_before_first_chunk_and_updates_usage_sink(
    error: Exception,
) -> None:
    primary = _ScriptedStreamProvider(
        error_before_first=error,
        pollute_sink_before_error=True,
    )
    backup = _ScriptedStreamProvider(
        chunks=("hel", "lo"),
        usage={"prompt_tokens": 11, "completion_tokens": 22},
    )
    fb = FallbackProvider([primary, backup])

    sink: list[LLMResponse] = []
    chunks = [
        chunk
        async for chunk in fb.stream(
            [{"role": "user", "content": "hi"}],
            usage_sink=sink,
        )
    ]

    assert chunks == ["hel", "lo"]
    assert primary.calls == 1
    assert backup.calls == 1
    assert len(sink) == 1
    assert sink[0].content == "hello"
    assert sink[0].input_tokens == 11
    assert sink[0].output_tokens == 22


async def test_fallback_stream_fails_over_on_sync_stream_call_error() -> None:
    primary = _ScriptedStreamProvider(
        error_on_stream_call=ProviderError("connect fail")
    )
    backup = _ScriptedStreamProvider(chunks=("ok",))
    fb = FallbackProvider([primary, backup])

    chunks = [chunk async for chunk in fb.stream([{"role": "user", "content": "hi"}])]
    assert chunks == ["ok"]
    assert primary.calls == 1
    assert backup.calls == 1


async def test_fallback_stream_propagates_mid_stream_error_without_splicing() -> None:
    primary = _ScriptedStreamProvider(
        chunks=("part1",),
        error_after_chunks=ProviderError("dropped mid-stream"),
    )
    backup = _ScriptedStreamProvider(chunks=("backup",))
    fb = FallbackProvider([primary, backup])

    received: list[str] = []
    sink: list[LLMResponse] = []
    with pytest.raises(ProviderError, match="dropped mid-stream"):
        async for chunk in fb.stream(
            [{"role": "user", "content": "hi"}],
            usage_sink=sink,
        ):
            received.append(chunk)

    assert received == ["part1"]
    assert primary.calls == 1
    assert backup.calls == 0
    assert sink == []


@pytest.mark.parametrize(
    "error",
    [
        PermanentError("401"),
        asyncio.CancelledError(),
    ],
)
async def test_fallback_stream_propagates_non_failover_errors(
    error: BaseException,
) -> None:
    primary = _ScriptedStreamProvider(error_before_first=error)
    backup = _ScriptedStreamProvider(chunks=("unused",))
    fb = FallbackProvider([primary, backup])

    with pytest.raises(type(error)):
        async for _ in fb.stream([{"role": "user", "content": "hi"}]):
            pass

    assert primary.calls == 1
    assert backup.calls == 0


async def test_fallback_stream_empty_success_does_not_failover() -> None:
    primary = _ScriptedStreamProvider(chunks=())
    backup = _ScriptedStreamProvider(chunks=("backup",))
    fb = FallbackProvider([primary, backup])

    sink: list[LLMResponse] = []
    chunks = [
        chunk
        async for chunk in fb.stream(
            [{"role": "user", "content": "hi"}],
            usage_sink=sink,
        )
    ]
    assert chunks == []
    assert primary.calls == 1
    assert backup.calls == 0
    assert len(sink) == 1


async def test_fallback_stream_raises_type_error_for_non_streaming_provider() -> None:
    fb = FallbackProvider([_MinimalProvider(), MockProvider(responses=["b"])])
    with pytest.raises(TypeError, match="does not support streaming"):
        async for _ in fb.stream([{"role": "user", "content": "hi"}]):
            pass


async def test_fallback_stream_raises_last_error_when_all_fail() -> None:
    primary = _ScriptedStreamProvider(error_before_first=RateLimitError("429"))
    backup = _ScriptedStreamProvider(error_before_first=ProviderError("502"))
    fb = FallbackProvider([primary, backup])

    with pytest.raises(ProviderError, match="502"):
        async for _ in fb.stream([{"role": "user", "content": "hi"}]):
            pass

    assert primary.calls == 1
    assert backup.calls == 1


# ---------------------------------------------------------------------------
# Router failover and Router.as_provider()
# ---------------------------------------------------------------------------


async def test_router_default_failover_false_preserves_static_behavior() -> None:
    primary = MockProvider(exception=RateLimitError("429"))
    backup = MockProvider(responses=["backup"])
    router = Router(
        rules=[
            RouteRule(
                name="premium",
                provider=primary,
                predicate=lambda prompt, ctx: ctx.get("tier") == "premium",
            )
        ],
        fallback=backup,
    )

    with pytest.raises(RateLimitError):
        await router.run(
            consensus,
            "hello",
            context={"tier": "premium"},
            num_samples=1,
            retry=RetryConfig(max_retries=0),
        )

    assert primary.call_count == 1
    assert backup.call_count == 0


@pytest.mark.parametrize(
    "error",
    [
        RateLimitError("429"),
        ProviderError("503"),
    ],
)
async def test_router_run_failover_true_switches_to_fallback(error: Exception) -> None:
    primary = MockProvider(exception=error)
    backup = MockProvider(responses=["from-backup"])
    router = Router(
        rules=[
            RouteRule(
                name="premium",
                provider=primary,
                predicate=lambda prompt, ctx: ctx.get("tier") == "premium",
            )
        ],
        fallback=backup,
        failover=True,
    )

    result = await router.run(
        consensus,
        "hello",
        context={"tier": "premium"},
        num_samples=1,
        retry=RetryConfig(max_retries=0),
    )

    assert result.value == "from-backup"
    assert primary.call_count == 1
    assert backup.call_count == 1


async def test_router_run_failover_propagates_permanent_and_cancelled() -> None:
    from executionkit.types import PatternResult

    async def direct_pattern(
        provider: LLMProvider, prompt: str, **kwargs: Any
    ) -> PatternResult[str]:
        resp = await provider.complete([{"role": "user", "content": prompt}])
        return PatternResult(value=resp.content)

    for err in (PermanentError("401"), asyncio.CancelledError()):
        primary = _MinimalProvider(exception=err)
        backup = MockProvider(responses=["backup"])
        router = Router(
            rules=[
                RouteRule(
                    name="all",
                    provider=primary,
                    predicate=lambda prompt, ctx: True,
                )
            ],
            fallback=backup,
            failover=True,
        )

        with pytest.raises(type(err)):
            await router.run(direct_pattern, "hello")

        assert primary.calls == 1
        assert backup.call_count == 0


async def test_router_run_failover_does_not_double_call_fallback() -> None:
    primary = MockProvider(responses=["primary"])
    backup = MockProvider(exception=ProviderError("backup-down"))
    router = Router(
        rules=[
            RouteRule(
                name="never",
                provider=primary,
                predicate=lambda prompt, ctx: False,
            )
        ],
        fallback=backup,
        failover=True,
    )

    with pytest.raises(ProviderError, match="backup-down"):
        await router.run(
            consensus,
            "hello",
            num_samples=1,
            retry=RetryConfig(max_retries=0),
        )

    assert primary.call_count == 0
    assert backup.call_count == 1


async def test_router_as_provider_protocols_tools_and_streaming() -> None:
    primary = _ScriptedStreamProvider(error_before_first=RateLimitError("429"))
    backup = _ScriptedStreamProvider(chunks=("hi", "!"))
    router = Router(
        rules=[
            RouteRule(
                name="long",
                provider=primary,
                predicate=lambda prompt, ctx: len(prompt) > 5,
            )
        ],
        fallback=backup,
        failover=True,
    )

    adapter = router.as_provider()
    assert isinstance(adapter, LLMProvider)
    assert isinstance(adapter, StreamingProvider)
    assert _provider_supports_tools(adapter) is True

    # Non-tool provider in rules makes supports_tools False.
    mixed_router = Router(
        rules=[
            RouteRule(
                name="minimal",
                provider=_MinimalProvider(),
                predicate=lambda prompt, ctx: True,
            )
        ],
        fallback=MockProvider(responses=["ok"]),
    )
    assert _provider_supports_tools(mixed_router.as_provider()) is False

    # Streaming failover through adapter.
    sink: list[LLMResponse] = []
    chunks = [
        chunk
        async for chunk in adapter.stream(
            [{"role": "user", "content": "a long prompt"}],
            usage_sink=sink,
        )
    ]
    assert chunks == ["hi", "!"]
    assert primary.calls == 1
    assert backup.calls == 1
    assert len(sink) == 1


async def test_router_as_provider_non_streaming_raises_type_error() -> None:
    router = Router(rules=[], fallback=_MinimalProvider())
    adapter = router.as_provider()
    with pytest.raises(TypeError, match="does not support streaming"):
        adapter.stream([{"role": "user", "content": "hi"}])


async def test_router_as_provider_integrates_with_kit_workflow_and_pipe() -> None:
    primary = MockProvider(exception=ProviderError("primary down"))
    backup = MockProvider(responses=["recovered"])
    router = Router(
        rules=[
            RouteRule(
                name="premium",
                provider=primary,
                predicate=lambda prompt, ctx: ctx.get("tier") == "premium",
            )
        ],
        fallback=backup,
        failover=True,
    )
    provider = router.as_provider(context={"tier": "premium", "prompt": "ignored"})

    # 1. Kit
    kit = Kit(provider)
    kit_res = await kit.consensus(
        "hello", num_samples=1, retry=RetryConfig(max_retries=0)
    )
    assert kit_res.value == "recovered"

    # Kit react() works because both primary and backup support tools.
    @tool
    def echo(text: str) -> str:
        """Echo text."""
        return text

    react_res = await kit.react(
        "say hi",
        [echo],
        retry=RetryConfig(max_retries=0),
    )
    assert react_res.value == "recovered"

    # 2. pipe()
    async def step_one(p: LLMProvider, prompt: str, **kwargs: Any) -> Any:
        return await consensus(
            p, prompt, num_samples=1, retry=RetryConfig(max_retries=0)
        )

    pipe_res = await pipe(provider, "hello", step_one)
    assert pipe_res.value == "recovered"

    # 3. Workflow
    async def wf_step(ctx: dict[str, Any]) -> Any:
        return await consensus(
            provider, "hello", num_samples=1, retry=RetryConfig(max_retries=0)
        )

    wf = Workflow([Step("answer", wf_step)])
    wf_res = await wf.run()
    assert wf_res.outputs["answer"] == "recovered"


def test_extract_prompt_handles_message_variants() -> None:
    assert _extract_prompt([]) == ""
    assert _extract_prompt([{"role": "system", "content": "sys"}]) == "sys"
    assert (
        _extract_prompt(
            [
                {"role": "user", "content": "first"},
                {"role": "assistant", "content": "reply"},
                {"role": "user", "content": "second"},
            ]
        )
        == "second"
    )
    assert (
        _extract_prompt(
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "line 1"},
                        {"type": "text", "text": "line 2"},
                    ],
                }
            ]
        )
        == "line 1\nline 2"
    )


# ---------------------------------------------------------------------------
# Interaction with with_retry() and checked_complete() / checked_stream()
# ---------------------------------------------------------------------------


async def test_fallback_with_retry_skips_retry_when_backup_succeeds() -> None:
    primary = MockProvider(exception=RateLimitError("429", retry_after=0.0))
    backup = MockProvider(responses=["healthy"])
    fb = FallbackProvider([primary, backup])

    attempts = 0

    def _on_attempt(attempt: int) -> None:
        nonlocal attempts
        attempts = attempt

    cfg = RetryConfig(max_retries=2, base_delay=0.0, max_delay=0.0)
    response = await with_retry(
        fb.complete,
        cfg,
        [{"role": "user", "content": "hi"}],
        _before_attempt=_on_attempt,
    )

    assert response.content == "healthy"
    assert attempts == 1
    assert primary.call_count == 1
    assert backup.call_count == 1


async def test_fallback_provider_with_retry_retries_chain_when_all_fail() -> None:
    primary = _FlakyProvider(
        [
            RateLimitError("429-1", retry_after=0.0),
            RateLimitError("429-2", retry_after=0.0),
        ],
        response="primary-ok",
    )
    backup = _FlakyProvider(
        [ProviderError("503-1")],
        response="backup-recovered-on-retry",
    )
    fb = FallbackProvider([primary, backup])

    cfg = RetryConfig(max_retries=2, base_delay=0.0, max_delay=0.0)
    response = await with_retry(
        fb.complete,
        cfg,
        [{"role": "user", "content": "hi"}],
    )

    assert response.content == "backup-recovered-on-retry"
    assert primary.calls == 2
    assert backup.calls == 2


async def test_fallback_provider_with_checked_complete_and_checked_stream() -> None:
    from executionkit.cost import CostTracker

    primary = _ScriptedStreamProvider(error_before_first=RateLimitError("429"))
    backup = _ScriptedStreamProvider(
        chunks=("ok",),
        usage={"prompt_tokens": 3, "completion_tokens": 4},
    )
    fb = FallbackProvider([primary, backup])

    tracker = CostTracker()
    res = await checked_complete(
        fb,
        [{"role": "user", "content": "hi"}],
        tracker,
        budget=None,
        retry=RetryConfig(max_retries=0),
    )
    assert res.content == "ok"
    assert tracker.to_usage().llm_calls == 1

    stream_tracker = CostTracker()
    stream_result = await checked_stream(
        fb,
        [{"role": "user", "content": "hi"}],
        stream_tracker,
        budget=None,
        retry=None,
    )
    text = "".join([chunk async for chunk in stream_result.text_stream])
    assert text == "ok"
    assert stream_tracker.to_usage().input_tokens == 3
    assert stream_tracker.to_usage().output_tokens == 4


async def test_fallback_stream_does_not_failover_after_tool_call_delta_frame() -> None:
    """Once a tool-only SSE round emits a tool_calls delta, errors do not fail over."""
    try:
        import httpx
    except ImportError:
        pytest.skip("httpx not installed")

    from executionkit.provider import Provider

    class _PartialToolCallBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
                b'"type":"function","function":{"name":"search","arguments":"{\\"q\\":"}}]}}]}\n'
            )
            raise httpx.ReadError("connection dropped mid tool call")

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_PartialToolCallBody(),
        )

    primary = Provider(base_url="http://localhost:1234/v1", model="m")
    object.__setattr__(primary, "_use_httpx", True)
    object.__setattr__(
        primary,
        "_client",
        httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )
    backup = _ScriptedStreamProvider(chunks=("should-not-run",))
    fb = FallbackProvider([primary, backup])

    sink: list[LLMResponse] = []
    with pytest.raises(ProviderError, match="Transport failure"):
        async for _ in fb.stream(
            [{"role": "user", "content": "search"}],
            tools=[{"type": "function", "function": {"name": "search"}}],
            usage_sink=sink,
        ):
            pass

    assert backup.calls == 0
    assert sink == []
    await primary.aclose()


async def test_fallback_stream_tool_only_round_succeeds_without_failover() -> None:
    """A successful tool-only round records tool_calls without failing over."""
    from executionkit import ToolCall

    tc = ToolCall(id="call_1", name="ping", arguments={"x": 1})
    primary = MockProvider(
        responses=[
            LLMResponse(
                content="",
                tool_calls=(tc,),
                finish_reason="tool_calls",
            )
        ]
    )
    backup = MockProvider(responses=["backup"])
    fb = FallbackProvider([primary, backup])

    sink: list[LLMResponse] = []
    chunks = [
        c async for c in fb.stream([{"role": "user", "content": "hi"}], usage_sink=sink)
    ]
    assert chunks == []
    assert primary.call_count == 1
    assert backup.call_count == 0
    assert len(sink) == 1
    assert sink[0].tool_calls == (tc,)
    assert sink[0].finish_reason == "tool_calls"
