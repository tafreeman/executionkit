"""Tests for kit.py — Kit session class."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from executionkit._mock import MockProvider
from executionkit.engine.rate_bucket import TokenBucket
from executionkit.kit import Kit
from executionkit.provider import LLMResponse
from executionkit.types import PatternResult, TokenUsage, Tool

if TYPE_CHECKING:
    from collections.abc import Sequence

    from tests.conftest import FakeClock

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_response(
    content: str = "response",
    input_tokens: int = 10,
    output_tokens: int = 5,
) -> LLMResponse:
    return LLMResponse(
        content=content,
        usage=MappingProxyType(
            {
                "prompt_tokens": input_tokens,
                "completion_tokens": output_tokens,
            }
        ),
    )


def _make_result(
    value: str = "result",
    input_tokens: int = 10,
    output_tokens: int = 5,
    llm_calls: int = 1,
) -> PatternResult[str]:
    return PatternResult(
        value=value,
        cost=TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            llm_calls=llm_calls,
        ),
    )


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def provider() -> MockProvider:
    return MockProvider(responses=["answer"])


@pytest.fixture
def kit(provider: MockProvider) -> Kit:
    return Kit(provider)


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


def test_kit_stores_provider(provider: MockProvider) -> None:
    kit = Kit(provider)
    assert kit.provider is provider


def test_kit_initial_usage_is_zero(kit: Kit) -> None:
    assert kit.usage == TokenUsage()


def test_kit_track_cost_false_returns_zero_usage(provider: MockProvider) -> None:
    kit = Kit(provider, track_cost=False)
    assert kit.usage == TokenUsage()


# ---------------------------------------------------------------------------
# consensus delegation
# ---------------------------------------------------------------------------


async def test_kit_consensus_delegates_to_consensus_fn(provider: MockProvider) -> None:
    expected = _make_result(
        "consensus_answer", input_tokens=50, output_tokens=20, llm_calls=5
    )
    with patch(
        "executionkit.kit.consensus", new=AsyncMock(return_value=expected)
    ) as mock_fn:
        kit = Kit(provider)
        result = await kit.consensus("prompt", num_samples=5)

    mock_fn.assert_called_once_with(provider, "prompt", num_samples=5)
    assert result is expected


async def test_kit_consensus_accumulates_cost(provider: MockProvider) -> None:
    result1 = _make_result(input_tokens=20, output_tokens=10, llm_calls=2)
    result2 = _make_result(input_tokens=30, output_tokens=15, llm_calls=3)
    with patch(
        "executionkit.kit.consensus", new=AsyncMock(side_effect=[result1, result2])
    ):
        kit = Kit(provider)
        await kit.consensus("p1")
        await kit.consensus("p2")

    assert kit.usage.input_tokens == 50
    assert kit.usage.output_tokens == 25
    assert kit.usage.llm_calls == 5


async def test_kit_consensus_no_tracking(provider: MockProvider) -> None:
    expected = _make_result(input_tokens=20, output_tokens=10, llm_calls=2)
    with patch("executionkit.kit.consensus", new=AsyncMock(return_value=expected)):
        kit = Kit(provider, track_cost=False)
        await kit.consensus("prompt")

    assert kit.usage == TokenUsage()


# ---------------------------------------------------------------------------
# refine delegation
# ---------------------------------------------------------------------------


async def test_kit_refine_delegates_to_refine_loop(provider: MockProvider) -> None:
    expected = _make_result("refined", input_tokens=40, output_tokens=30, llm_calls=4)
    with patch(
        "executionkit.kit.refine_loop", new=AsyncMock(return_value=expected)
    ) as mock_fn:
        kit = Kit(provider)
        result = await kit.refine("prompt", max_iterations=3)

    mock_fn.assert_called_once_with(provider, "prompt", max_iterations=3)
    assert result is expected


async def test_kit_refine_accumulates_cost(provider: MockProvider) -> None:
    expected = _make_result(input_tokens=15, output_tokens=8, llm_calls=3)
    with patch("executionkit.kit.refine_loop", new=AsyncMock(return_value=expected)):
        kit = Kit(provider)
        await kit.refine("prompt")

    assert kit.usage.input_tokens == 15
    assert kit.usage.output_tokens == 8
    assert kit.usage.llm_calls == 3


# ---------------------------------------------------------------------------
# react delegation
# ---------------------------------------------------------------------------


async def test_kit_react_delegates_to_react_loop(provider: MockProvider) -> None:
    tools: list[Tool] = []
    expected = _make_result(
        "react_answer", input_tokens=60, output_tokens=25, llm_calls=4
    )
    with patch(
        "executionkit.kit.react_loop", new=AsyncMock(return_value=expected)
    ) as mock_fn:
        kit = Kit(provider)
        result = await kit.react("prompt", tools, max_rounds=4)

    mock_fn.assert_called_once_with(provider, "prompt", tools, max_rounds=4)
    assert result is expected


async def test_kit_react_accumulates_cost(provider: MockProvider) -> None:
    expected = _make_result(input_tokens=25, output_tokens=12, llm_calls=3)
    with patch("executionkit.kit.react_loop", new=AsyncMock(return_value=expected)):
        kit = Kit(provider)
        await kit.react("prompt", [])

    assert kit.usage.input_tokens == 25
    assert kit.usage.output_tokens == 12
    assert kit.usage.llm_calls == 3


async def test_kit_react_rejects_non_tool_calling_provider() -> None:
    """react() raises TypeError when the provider is not a ToolCallingProvider."""

    class NoToolsProvider:
        """Satisfies LLMProvider (has complete) but not ToolCallingProvider."""

        async def complete(
            self,
            messages: Sequence[dict[str, Any]],
            *,
            temperature: float | None = None,
            max_tokens: int | None = None,
            tools: Sequence[dict[str, Any]] | None = None,
            **kwargs: Any,
        ) -> LLMResponse:
            raise NotImplementedError

    kit = Kit(NoToolsProvider())
    with pytest.raises(TypeError, match="ToolCallingProvider"):
        await kit.react("prompt", [])


async def test_kit_react_rejects_provider_with_supports_tools_false() -> None:
    """react() must also reject a provider that has supports_tools=False.

    @runtime_checkable only checks that the attribute *exists*, so a provider
    with supports_tools=False would pass isinstance() — _provider_supports_tools
    closes this gap.  Both kit.py and react_loop.py must use the helper.
    """
    from executionkit.patterns.react_loop import react_loop

    class FalseToolsProvider:
        """Has supports_tools attribute but set to False — structural isinstance
        check passes; value check must catch it."""

        supports_tools: bool = False

        async def complete(
            self,
            messages: Sequence[dict[str, Any]],
            *,
            temperature: float | None = None,
            max_tokens: int | None = None,
            tools: Sequence[dict[str, Any]] | None = None,
            **kwargs: Any,
        ) -> LLMResponse:
            raise NotImplementedError

    bad_provider = FalseToolsProvider()

    # kit.py path
    kit = Kit(bad_provider)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ToolCallingProvider"):
        await kit.react("prompt", [])

    # react_loop.py path — _validate_react_loop_args called directly
    with pytest.raises(TypeError, match="ToolCallingProvider"):
        await react_loop(bad_provider, "prompt", [])  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# pipe delegation
# ---------------------------------------------------------------------------


async def test_kit_pipe_delegates_to_pipe_fn(provider: MockProvider) -> None:
    async def dummy_step(p: Any, prompt: str, **kwargs: Any) -> PatternResult[str]:
        return PatternResult(value=prompt + "_done", cost=TokenUsage())

    expected = _make_result("pipe_done", input_tokens=30, output_tokens=15, llm_calls=2)
    with patch(
        "executionkit.kit.pipe", new=AsyncMock(return_value=expected)
    ) as mock_fn:
        kit = Kit(provider)
        result = await kit.pipe("prompt", dummy_step)

    mock_fn.assert_called_once_with(provider, "prompt", dummy_step)
    assert result is expected


async def test_kit_pipe_accumulates_cost(provider: MockProvider) -> None:
    expected = _make_result(input_tokens=18, output_tokens=9, llm_calls=2)
    with patch("executionkit.kit.pipe", new=AsyncMock(return_value=expected)):
        kit = Kit(provider)
        await kit.pipe("prompt")

    assert kit.usage.input_tokens == 18
    assert kit.usage.output_tokens == 9
    assert kit.usage.llm_calls == 2


# ---------------------------------------------------------------------------
# Cumulative tracking across mixed calls
# ---------------------------------------------------------------------------


async def test_kit_usage_accumulates_across_different_patterns(
    provider: MockProvider,
) -> None:
    r1 = _make_result(input_tokens=10, output_tokens=5, llm_calls=1)
    r2 = _make_result(input_tokens=20, output_tokens=10, llm_calls=2)
    r3 = _make_result(input_tokens=30, output_tokens=15, llm_calls=3)

    with (
        patch("executionkit.kit.consensus", new=AsyncMock(return_value=r1)),
        patch("executionkit.kit.refine_loop", new=AsyncMock(return_value=r2)),
        patch("executionkit.kit.react_loop", new=AsyncMock(return_value=r3)),
    ):
        kit = Kit(provider)
        await kit.consensus("p1")
        await kit.refine("p2")
        await kit.react("p3", [])

    assert kit.usage.input_tokens == 60
    assert kit.usage.output_tokens == 30
    assert kit.usage.llm_calls == 6


# ---------------------------------------------------------------------------
# Cost recording when a pattern raises
# ---------------------------------------------------------------------------


async def test_kit_records_partial_cost_when_pattern_raises(
    provider: MockProvider,
) -> None:
    """A raised ExecutionKit error carries the cost accrued before it aborted;
    Kit.usage must reflect that spend instead of silently dropping it."""
    from executionkit.provider import BudgetExhaustedError

    err = BudgetExhaustedError(
        "over budget",
        cost=TokenUsage(input_tokens=12, output_tokens=4, llm_calls=2),
    )
    with patch("executionkit.kit.consensus", new=AsyncMock(side_effect=err)):
        kit = Kit(provider)
        with pytest.raises(BudgetExhaustedError):
            await kit.consensus("p")

    assert kit.usage.llm_calls == 2
    assert kit.usage.input_tokens == 12
    assert kit.usage.output_tokens == 4


async def test_kit_records_cost_on_failure_end_to_end() -> None:
    """Through the real refine pattern: the budget trips mid-run, and the one
    call dispatched before it is still counted in Kit.usage."""
    from executionkit.provider import BudgetExhaustedError

    async def never_good(value: str, _provider: object) -> float:
        return 0.0

    kit = Kit(MockProvider(responses=["draft", "again"]))
    with pytest.raises(BudgetExhaustedError):
        await kit.refine(
            "improve",
            evaluator=never_good,
            max_cost=TokenUsage(llm_calls=1),
            max_iterations=3,
        )

    # The initial generation reserved one call before the budget tripped.
    assert kit.usage.llm_calls == 1


# ---------------------------------------------------------------------------
# Deterministic smoke tests (use real MockProvider without patching)
# ---------------------------------------------------------------------------


async def test_kit_consensus_smoke_with_mock_provider() -> None:
    """End-to-end: Kit.consensus calls through with MockProvider."""
    # consensus runs 5 samples by default; provide 5 identical answers
    p = MockProvider(responses=["the answer"] * 5)
    kit = Kit(p)
    result = await kit.consensus("What is 2+2?", num_samples=5)

    assert result.value == "the answer"
    assert kit.usage.llm_calls == 5
    assert kit.usage.input_tokens >= 0


async def test_kit_pipe_smoke_no_steps() -> None:
    """pipe with no steps returns prompt unchanged."""
    p = MockProvider(responses=[])
    kit = Kit(p)
    result = await kit.pipe("hello world")

    assert result.value == "hello world"
    assert kit.usage == TokenUsage()


# ---------------------------------------------------------------------------
# map_reduce delegation
# ---------------------------------------------------------------------------


async def test_kit_map_reduce_delegates_to_map_reduce_fn(
    provider: MockProvider,
) -> None:
    expected = _make_result("combined", input_tokens=30, output_tokens=15, llm_calls=3)
    with patch(
        "executionkit.kit.map_reduce", new=AsyncMock(return_value=expected)
    ) as mock_fn:
        kit = Kit(provider)
        result = await kit.map_reduce(
            ["a", "b"],
            map_prompt_template="Summarize: {item}",
            reduce_prompt_template="Combine: {mapped_outputs}",
        )

    mock_fn.assert_called_once_with(
        provider,
        ["a", "b"],
        map_prompt_template="Summarize: {item}",
        reduce_prompt_template="Combine: {mapped_outputs}",
    )
    assert result is expected


async def test_kit_map_reduce_accumulates_cost(provider: MockProvider) -> None:
    expected = _make_result(input_tokens=30, output_tokens=15, llm_calls=3)
    with patch("executionkit.kit.map_reduce", new=AsyncMock(return_value=expected)):
        kit = Kit(provider)
        await kit.map_reduce(
            ["x"],
            map_prompt_template="Summarize: {item}",
            reduce_prompt_template="Combine: {mapped_outputs}",
        )

    assert kit.usage.input_tokens == 30
    assert kit.usage.output_tokens == 15
    assert kit.usage.llm_calls == 3


async def test_kit_map_reduce_smoke_with_mock_provider() -> None:
    """End-to-end: Kit.map_reduce calls through with MockProvider and cost
    is reflected in kit.usage."""
    # 2 map responses + 1 reduce response
    p = MockProvider(responses=["summary_x", "summary_y", "final_answer"])
    kit = Kit(p)
    result = await kit.map_reduce(
        ["x", "y"],
        map_prompt_template="Summarize this: {item}",
        reduce_prompt_template="Combine these summaries: {mapped_outputs}",
    )

    assert result.value == "final_answer"
    assert result.metadata["map_count"] == 2
    assert result.metadata["total_calls"] == 3
    # Cost attribution: kit.usage must reflect the 3 LLM calls made.
    assert kit.usage.llm_calls == 3


# ---------------------------------------------------------------------------
# Kit.turn — multi-turn conversation state
# ---------------------------------------------------------------------------


async def test_kit_turn_accumulates_messages() -> None:
    kit = Kit(MockProvider(responses=["hi there", "bye now"]))

    result1 = await kit.turn("hello")
    assert result1.value == "hi there"
    assert [m["role"] for m in kit.messages] == ["user", "assistant"]

    result2 = await kit.turn("goodbye")
    assert result2.value == "bye now"
    assert [m["role"] for m in kit.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert kit.messages[2] == {"role": "user", "content": "goodbye"}


async def test_kit_turn_passes_prior_history_to_provider() -> None:
    provider = MockProvider(responses=["a", "b"])
    kit = Kit(provider)

    await kit.turn("first")
    await kit.turn("second")

    # On the 2nd turn the provider must see the full prior transcript + new turn.
    assert provider.last_call is not None
    roles = [m["role"] for m in provider.last_call.messages]
    assert roles == ["user", "assistant", "user"]
    assert provider.last_call.messages[-1]["content"] == "second"


async def test_kit_turn_uses_seed_messages() -> None:
    provider = MockProvider(responses=["ok"])
    kit = Kit(provider, messages=[{"role": "system", "content": "be terse"}])

    await kit.turn("hi")

    assert provider.last_call is not None
    assert provider.last_call.messages[0] == {
        "role": "system",
        "content": "be terse",
    }


async def test_kit_turn_accumulates_cost() -> None:
    kit = Kit(MockProvider(responses=[_make_response("ans", 7, 3)]))

    await kit.turn("hi")

    assert kit.usage.input_tokens == 7
    assert kit.usage.output_tokens == 3
    assert kit.usage.llm_calls == 1


async def test_kit_turn_rejects_non_tool_calling_provider() -> None:
    class NoToolsProvider:
        async def complete(
            self,
            messages: Sequence[dict[str, Any]],
            *,
            temperature: float | None = None,
            max_tokens: int | None = None,
            tools: Sequence[dict[str, Any]] | None = None,
            **kwargs: Any,
        ) -> LLMResponse:
            raise NotImplementedError

    kit = Kit(NoToolsProvider())
    with pytest.raises(TypeError, match="ToolCallingProvider"):
        await kit.turn("hi")


async def test_kit_turn_failure_leaves_messages_unchanged() -> None:
    """A failed turn must not leave a dangling user message in the transcript."""
    from executionkit.provider import BudgetExhaustedError

    err = BudgetExhaustedError("over budget", cost=TokenUsage(llm_calls=1))
    kit = Kit(MockProvider(responses=["seed"]), messages=[{"role": "user", "x": "y"}])
    before = list(kit.messages)

    with (
        patch("executionkit.kit.react_loop", new=AsyncMock(side_effect=err)),
        pytest.raises(BudgetExhaustedError),
    ):
        await kit.turn("hi")

    assert kit.messages == before


# ---------------------------------------------------------------------------
# Rate limiting via TokenBucket
# ---------------------------------------------------------------------------

# A rate fast enough that acquire() never blocks meaningfully in tests, and a
# capacity large enough to absorb several back-to-back dispatches without refill.
_FAST_RATE = 1_000_000.0
_BURST_CAPACITY = 100.0


class _SpyBucket(TokenBucket):
    """TokenBucket that counts how many times ``acquire`` is awaited."""

    def __init__(self, rate: float, capacity: float) -> None:
        super().__init__(rate=rate, capacity=capacity)
        self.acquire_calls = 0

    async def acquire(self) -> None:
        self.acquire_calls += 1
        await super().acquire()


async def test_kit_rate_limiter_none_leaves_behaviour_unchanged() -> None:
    """rate_limiter=None (the default) must not alter dispatch behaviour."""
    p = MockProvider(responses=["the answer"] * 5)
    kit = Kit(p)
    assert kit._rate_limiter is None

    result = await kit.consensus("What is 2+2?", num_samples=5)

    assert result.value == "the answer"
    assert kit.usage.llm_calls == 5


async def test_kit_rate_limiter_dispatch_spends_one_token(
    fake_clock: FakeClock,
) -> None:
    """One dispatch takes one token, however many LLM calls the pattern makes."""
    bucket = TokenBucket(rate=1.0, capacity=2.0)
    p = MockProvider(responses=["the answer"] * 5)
    kit = Kit(p, rate_limiter=bucket)

    result = await kit.consensus("What is 2+2?", num_samples=5)

    assert result.value == "the answer"
    assert kit.usage.llm_calls == 5
    await bucket.acquire()
    assert fake_clock.sleeps == []  # the second token was still there
    await bucket.acquire()
    assert fake_clock.sleeps == [1.0]  # and there was no third


async def test_kit_rate_limiter_acquire_invoked_per_dispatch() -> None:
    """Every pattern dispatch funnels through _run_tracked and acquires a token."""
    bucket = _SpyBucket(rate=_FAST_RATE, capacity=_BURST_CAPACITY)
    p = MockProvider(responses=["x"] * 12)
    kit = Kit(p, rate_limiter=bucket)

    r1 = _make_result(input_tokens=1, output_tokens=1, llm_calls=1)
    r2 = _make_result(input_tokens=1, output_tokens=1, llm_calls=1)
    r3 = _make_result(input_tokens=1, output_tokens=1, llm_calls=1)
    with (
        patch("executionkit.kit.consensus", new=AsyncMock(return_value=r1)),
        patch("executionkit.kit.refine_loop", new=AsyncMock(return_value=r2)),
        patch("executionkit.kit.react_loop", new=AsyncMock(return_value=r3)),
    ):
        await kit.consensus("p1")
        await kit.refine("p2")
        await kit.react("p3", [])

    # Three dispatches -> three acquire() awaits.
    assert bucket.acquire_calls == 3


async def test_kit_rate_limiter_acquire_runs_before_pattern() -> None:
    """The token is acquired before the wrapped coroutine runs, even on failure."""
    from executionkit.provider import BudgetExhaustedError

    bucket = _SpyBucket(rate=_FAST_RATE, capacity=_BURST_CAPACITY)
    kit = Kit(MockProvider(responses=["x"]), rate_limiter=bucket)

    err = BudgetExhaustedError("over budget", cost=TokenUsage(llm_calls=1))
    with (
        patch("executionkit.kit.consensus", new=AsyncMock(side_effect=err)),
        pytest.raises(BudgetExhaustedError),
    ):
        await kit.consensus("p")

    # acquire() still ran for the dispatch that ultimately raised.
    assert bucket.acquire_calls == 1
    assert kit.usage.llm_calls == 1


async def test_kit_rate_limiter_paces_streaming_calls() -> None:
    """Each streaming pattern call acquires exactly one rate-limit token."""
    bucket = _SpyBucket(rate=_FAST_RATE, capacity=_BURST_CAPACITY)
    kit = Kit(MockProvider(responses=["a", "b"]), rate_limiter=bucket)

    consensus = await kit.stream_consensus("p1")
    assert bucket.acquire_calls == 1
    async for _ in consensus.text_stream:
        pass

    react = await kit.stream_react_loop("p2")
    assert bucket.acquire_calls == 2
    async for _ in react.text_stream:
        pass


async def test_kit_rate_limiter_not_acquired_for_non_streaming_provider() -> None:
    """The StreamingProvider check fails before a token is spent."""

    class _Blocking:
        async def complete(self, messages: Any, **kwargs: Any) -> LLMResponse:
            return LLMResponse(content="")

    bucket = _SpyBucket(rate=_FAST_RATE, capacity=_BURST_CAPACITY)
    kit = Kit(_Blocking(), rate_limiter=bucket)  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="StreamingProvider"):
        await kit.stream_consensus("p")

    assert bucket.acquire_calls == 0


# ---------------------------------------------------------------------------
# Typed schema output on Kit.react(), Kit.turn(), and Kit.structured()
# ---------------------------------------------------------------------------


async def test_kit_react_with_schema_hydrates_and_tracks_usage() -> None:
    from dataclasses import dataclass

    @dataclass
    class _Answer:
        value: int

    provider = MockProvider(
        responses=[
            _make_response("not json", input_tokens=10, output_tokens=4),
            _make_response('{"value": 42}', input_tokens=15, output_tokens=6),
        ]
    )
    kit = Kit(provider)
    result = await kit.react("Compute", [], schema=_Answer, max_output_retries=2)

    assert result.value == _Answer(value=42)
    assert result.metadata["output_repair_attempts"] == 1
    assert result.metadata["validated"] is True
    assert kit.usage == TokenUsage(input_tokens=25, output_tokens=10, llm_calls=2)


async def test_kit_turn_with_schema_preserves_history_across_turns() -> None:
    from dataclasses import dataclass

    @dataclass
    class _Item:
        name: str

    provider = MockProvider(
        responses=[
            _make_response('{"name": "alpha"}', input_tokens=10, output_tokens=5),
            _make_response("Follow-up acknowledged", input_tokens=20, output_tokens=8),
        ]
    )
    kit = Kit(provider)

    turn1 = await kit.turn("Extract item", schema=_Item)
    assert turn1.value == _Item(name="alpha")
    assert len(kit.messages) == 2
    assert kit.messages[0] == {"role": "user", "content": "Extract item"}
    assert kit.messages[1] == {"role": "assistant", "content": '{"name": "alpha"}'}

    turn2 = await kit.turn("Confirm")
    assert turn2.value == "Follow-up acknowledged"
    assert len(kit.messages) == 4
    assert kit.usage == TokenUsage(input_tokens=30, output_tokens=13, llm_calls=2)


async def test_kit_turn_with_schema_rolls_back_messages_on_pattern_error() -> None:
    from dataclasses import dataclass

    from executionkit.errors import PatternError

    @dataclass
    class _Item:
        name: str

    provider = MockProvider(
        responses=[
            _make_response("not json", input_tokens=10, output_tokens=5),
            _make_response("still not json", input_tokens=12, output_tokens=6),
        ]
    )
    seed = [{"role": "system", "content": "Be concise."}]
    kit = Kit(provider, messages=seed)

    with pytest.raises(PatternError):
        await kit.turn("Extract item", schema=_Item, max_output_retries=1)

    # Messages are unchanged on failure, while partial cost is still recorded.
    assert kit.messages == seed
    assert kit.usage == TokenUsage(input_tokens=22, output_tokens=11, llm_calls=2)


async def test_kit_structured_delegates_and_tracks_usage() -> None:
    from dataclasses import dataclass

    @dataclass
    class _Summary:
        title: str

    provider = MockProvider(
        responses=[
            _make_response('{"title": "Report"}', input_tokens=14, output_tokens=7)
        ]
    )
    kit = Kit(provider)
    result = await kit.structured("Summarize", schema=_Summary)

    assert result.value == _Summary(title="Report")
    assert result.metadata["validated"] is True
    assert kit.usage == TokenUsage(input_tokens=14, output_tokens=7, llm_calls=1)


async def test_kit_structured_records_cost_on_failure() -> None:
    from executionkit.errors import PatternError

    provider = MockProvider(
        responses=[_make_response("not json", input_tokens=8, output_tokens=3)]
    )
    kit = Kit(provider)
    with pytest.raises(PatternError):
        await kit.structured("Return JSON", max_retries=0)

    assert kit.usage == TokenUsage(input_tokens=8, output_tokens=3, llm_calls=1)
