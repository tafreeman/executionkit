"""Tests for engine modules: retry, parallel, convergence, json_extraction."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from executionkit.engine import json_extraction
from executionkit.engine.convergence import ConvergenceDetector
from executionkit.engine.json_extraction import extract_json
from executionkit.engine.parallel import gather_resilient, gather_strict
from executionkit.engine.retry import DEFAULT_RETRY, RetryConfig, with_retry
from executionkit.provider import (
    PermanentError,
    ProviderError,
    RateLimitError,
)

# ---------------------------------------------------------------------------
# RetryConfig
# ---------------------------------------------------------------------------


class TestRetryConfig:
    def test_default_max_retries(self) -> None:
        assert RetryConfig().max_retries == 3

    def test_default_base_delay(self) -> None:
        assert RetryConfig().base_delay == 1.0

    def test_default_max_delay(self) -> None:
        assert RetryConfig().max_delay == 60.0

    def test_default_exponential_base(self) -> None:
        assert RetryConfig().exponential_base == 2.0

    def test_default_retryable_contains_rate_limit(self) -> None:
        assert RateLimitError in RetryConfig().retryable

    def test_default_retryable_contains_provider_error(self) -> None:
        assert ProviderError in RetryConfig().retryable

    def test_is_frozen(self) -> None:
        cfg = RetryConfig()
        with pytest.raises(AttributeError):
            cfg.max_retries = 5  # type: ignore[misc]

    def test_default_retry_is_instance(self) -> None:
        assert isinstance(DEFAULT_RETRY, RetryConfig)

    @pytest.mark.parametrize("max_retries", [-1, -2])
    def test_negative_max_retries_rejected(self, max_retries: int) -> None:
        """A negative budget made zero attempts, then raised RuntimeError."""
        with pytest.raises(ValueError, match="max_retries must be >= 0"):
            RetryConfig(max_retries=max_retries)

    def test_zero_max_retries_accepted(self) -> None:
        """0 is a valid budget — one attempt, no retries — not an error."""
        assert RetryConfig(max_retries=0).max_retries == 0


class TestRetryConfigShouldRetry:
    def test_should_retry_rate_limit_error(self) -> None:
        cfg = RetryConfig()
        assert cfg.should_retry(RateLimitError("limited")) is True

    def test_should_retry_provider_error(self) -> None:
        cfg = RetryConfig()
        assert cfg.should_retry(ProviderError("failed")) is True

    def test_should_not_retry_permanent_error(self) -> None:
        cfg = RetryConfig()
        assert cfg.should_retry(PermanentError("auth failed")) is False

    def test_should_not_retry_value_error(self) -> None:
        cfg = RetryConfig()
        assert cfg.should_retry(ValueError("bad")) is False

    def test_should_not_retry_runtime_error(self) -> None:
        cfg = RetryConfig()
        assert cfg.should_retry(RuntimeError("oops")) is False

    def test_custom_retryable_tuple(self) -> None:
        cfg = RetryConfig(retryable=(ValueError,))
        assert cfg.should_retry(ValueError("x")) is True
        assert cfg.should_retry(RateLimitError("x")) is False


class TestRetryConfigGetDelay:
    def test_attempt_1_within_base_delay(self) -> None:
        cfg = RetryConfig(base_delay=1.0, exponential_base=2.0)
        # Full jitter: uniform(0, cap) where cap = base_delay * 2^0 = 1.0
        delay = cfg.get_delay(1)
        assert 0.0 <= delay <= 1.0

    def test_attempt_2_within_doubled_cap(self) -> None:
        cfg = RetryConfig(base_delay=1.0, exponential_base=2.0)
        delay = cfg.get_delay(2)
        assert 0.0 <= delay <= 2.0

    def test_attempt_3_within_quadrupled_cap(self) -> None:
        cfg = RetryConfig(base_delay=1.0, exponential_base=2.0)
        delay = cfg.get_delay(3)
        assert 0.0 <= delay <= 4.0

    def test_delay_capped_at_max_delay(self) -> None:
        cfg = RetryConfig(base_delay=1.0, exponential_base=2.0, max_delay=5.0)
        # Attempt 10 would be 2^9 = 512 → capped at 5; jitter in [0, 5]
        delay = cfg.get_delay(10)
        assert 0.0 <= delay <= 5.0

    def test_delay_at_max_boundary(self) -> None:
        cfg = RetryConfig(base_delay=1.0, exponential_base=2.0, max_delay=4.0)
        delay = cfg.get_delay(3)
        assert 0.0 <= delay <= 4.0


# ---------------------------------------------------------------------------
# with_retry
# ---------------------------------------------------------------------------


class TestWithRetry:
    async def test_successful_call_returns_result(self) -> None:
        async def fn() -> str:
            return "ok"

        cfg = RetryConfig(max_retries=3)
        result = await with_retry(fn, cfg)
        assert result == "ok"

    async def test_before_attempt_runs_for_each_attempt(self) -> None:
        attempts: list[int] = []
        call_count = 0

        async def before_attempt(attempt: int) -> None:
            attempts.append(attempt)

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ProviderError("transient")
            return "ok"

        cfg = RetryConfig(max_retries=3, base_delay=0.0)
        result = await with_retry(fn, cfg, _before_attempt=before_attempt)
        assert result == "ok"
        assert attempts == [1, 2, 3]

    async def test_retries_on_retryable_error(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ProviderError("transient")
            return "success"

        cfg = RetryConfig(max_retries=3, base_delay=0.0)
        result = await with_retry(fn, cfg)
        assert result == "success"
        assert call_count == 3

    async def test_raises_after_max_retries_exhausted(self) -> None:
        async def fn() -> str:
            raise ProviderError("always fails")

        cfg = RetryConfig(max_retries=3, base_delay=0.0)
        with pytest.raises(ProviderError, match="always fails"):
            await with_retry(fn, cfg)

    async def test_raises_immediately_on_non_retryable(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise PermanentError("auth failed")

        cfg = RetryConfig(max_retries=3, base_delay=0.0)
        with pytest.raises(PermanentError):
            await with_retry(fn, cfg)

        # Should only have been called once — no retries on PermanentError
        assert call_count == 1

    async def test_max_retries_zero_calls_directly_without_retry(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            return "direct"

        cfg = RetryConfig(max_retries=0)
        result = await with_retry(fn, cfg)
        assert result == "direct"
        assert call_count == 1

    async def test_max_retries_zero_does_not_retry_on_error(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise ProviderError("oops")

        cfg = RetryConfig(max_retries=0)
        with pytest.raises(ProviderError):
            await with_retry(fn, cfg)

        assert call_count == 1

    async def test_cancelled_error_propagates_immediately(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise asyncio.CancelledError()

        cfg = RetryConfig(max_retries=3, base_delay=0.0)
        with pytest.raises(asyncio.CancelledError):
            await with_retry(fn, cfg)

        assert call_count == 1

    async def test_passes_args_and_kwargs_to_fn(self) -> None:
        async def fn(x: int, y: int = 0) -> int:
            return x + y

        cfg = RetryConfig(max_retries=1)
        result = await with_retry(fn, cfg, 3, y=4)
        assert result == 7

    @pytest.mark.parametrize(
        ("max_retries", "expected_calls"),
        [(0, 1), (1, 2), (3, 4)],
    )
    async def test_call_count_is_one_plus_max_retries_on_exhaustion(
        self, max_retries: int, expected_calls: int
    ) -> None:
        """max_retries counts retries *after* the initial call, not total calls."""
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise ProviderError("fail")

        cfg = RetryConfig(max_retries=max_retries, base_delay=0.0)
        with pytest.raises(ProviderError):
            await with_retry(fn, cfg)

        assert call_count == expected_calls

    async def test_succeeds_on_final_retry(self) -> None:
        """max_retries=2 must reach a third attempt: 1 initial call + 2 retries."""
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise ProviderError("transient")
            return "success"

        cfg = RetryConfig(max_retries=2, base_delay=0.0)
        result = await with_retry(fn, cfg)
        assert result == "success"
        assert call_count == 3

    async def test_rate_limit_retry_after_respected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RateLimitError.retry_after is a sleep lower bound (below the cap)."""
        import asyncio as _asyncio

        sleep_calls: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)

        monkeypatch.setattr(_asyncio, "sleep", fake_sleep)

        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RateLimitError("rate limited", retry_after=5.0)
            return "ok"

        cfg = RetryConfig(max_retries=2, base_delay=0.0, max_delay=1.0)
        result = await with_retry(fn, cfg)
        assert result == "ok"
        assert sleep_calls, "asyncio.sleep must have been called"
        assert sleep_calls[0] >= 5.0, f"Expected sleep >= 5.0s, got {sleep_calls[0]}"

    async def test_retry_after_above_max_retry_after_is_capped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A huge server Retry-After must not become a huge sleep or drain."""
        import asyncio as _asyncio

        sleep_calls: list[float] = []
        drain_calls: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)

        class _Bucket:
            async def acquire(self) -> None:
                return None

            def drain(self, seconds: float) -> None:
                drain_calls.append(seconds)

        monkeypatch.setattr(_asyncio, "sleep", fake_sleep)

        calls = 0

        async def fn() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RateLimitError("limited", retry_after=1e9)
            return "ok"

        cfg = RetryConfig(
            max_retries=1,
            base_delay=0.0,
            max_delay=1.0,
            max_retry_after=30.0,
            rate_limit_strategy=_Bucket(),  # type: ignore[arg-type]
        )
        assert await with_retry(fn, cfg) == "ok"
        assert sleep_calls == [30.0]
        assert drain_calls == [30.0]

    async def test_retry_after_below_cap_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio as _asyncio

        sleep_calls: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)

        monkeypatch.setattr(_asyncio, "sleep", fake_sleep)
        calls = 0

        async def fn() -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RateLimitError("limited", retry_after=7.0)
            return "ok"

        cfg = RetryConfig(max_retries=1, base_delay=0.0, max_retry_after=30.0)
        assert await with_retry(fn, cfg) == "ok"
        assert sleep_calls == [7.0]

    def test_max_retry_after_defaults_and_validates(self) -> None:
        assert RetryConfig().max_retry_after == 300.0
        with pytest.raises(ValueError, match="max_retry_after"):
            RetryConfig(max_retry_after=-1.0)


# ---------------------------------------------------------------------------
# gather_resilient
# ---------------------------------------------------------------------------


class TestGatherResilient:
    async def test_all_succeed_returns_results(self) -> None:
        async def task(n: int) -> int:
            return n * 2

        results = await gather_resilient([task(1), task(2), task(3)])
        assert results == [2, 4, 6]

    async def test_some_fail_exceptions_returned_as_values(self) -> None:
        async def ok() -> str:
            return "good"

        async def fail() -> str:
            raise ValueError("bad")

        results = await gather_resilient([ok(), fail(), ok()])
        assert results[0] == "good"
        assert isinstance(results[1], ValueError)
        assert results[2] == "good"

    async def test_all_fail_returns_all_exceptions(self) -> None:
        async def fail(msg: str) -> str:
            raise RuntimeError(msg)

        results = await gather_resilient([fail("a"), fail("b")])
        assert all(isinstance(r, RuntimeError) for r in results)

    async def test_empty_list_returns_empty(self) -> None:
        results = await gather_resilient([])
        assert results == []

    async def test_respects_max_concurrency(self) -> None:
        concurrent = 0
        max_seen = 0

        async def task() -> None:
            nonlocal concurrent, max_seen
            concurrent += 1
            max_seen = max(max_seen, concurrent)
            await asyncio.sleep(0.01)
            concurrent -= 1

        coros = [task() for _ in range(6)]
        await gather_resilient(coros, max_concurrency=2)
        assert max_seen <= 2

    async def test_preserves_order(self) -> None:
        async def task(n: int) -> int:
            # Sleep in reverse order to ensure order isn't based on completion
            await asyncio.sleep(0.01 * (5 - n))
            return n

        results = await gather_resilient([task(i) for i in range(5)])
        assert results == [0, 1, 2, 3, 4]

    async def test_invalid_max_concurrency_raises(self) -> None:
        with pytest.raises(ValueError, match="max_concurrency must be >= 1"):
            await gather_resilient([], max_concurrency=0)


# ---------------------------------------------------------------------------
# gather_strict
# ---------------------------------------------------------------------------


class TestGatherStrict:
    async def test_all_succeed_returns_results(self) -> None:
        async def task(n: int) -> int:
            return n + 10

        results = await gather_strict([task(1), task(2), task(3)])
        assert results == [11, 12, 13]

    async def test_one_fails_raises_exception_unwrapped(self) -> None:
        async def ok() -> str:
            return "fine"

        async def fail() -> str:
            raise ValueError("single failure")

        with pytest.raises(ValueError, match="single failure"):
            await gather_strict([ok(), fail(), ok()])

    async def test_multiple_failures_raises_exception_group(self) -> None:
        async def fail(msg: str) -> str:
            raise RuntimeError(msg)

        with pytest.raises(ExceptionGroup):
            await gather_strict([fail("a"), fail("b")])

    async def test_empty_list_returns_empty(self) -> None:
        results = await gather_strict([])
        assert results == []

    async def test_respects_max_concurrency(self) -> None:
        concurrent = 0
        max_seen = 0

        async def task() -> str:
            nonlocal concurrent, max_seen
            concurrent += 1
            max_seen = max(max_seen, concurrent)
            await asyncio.sleep(0.01)
            concurrent -= 1
            return "done"

        coros = [task() for _ in range(6)]
        await gather_strict(coros, max_concurrency=3)
        assert max_seen <= 3

    async def test_preserves_order(self) -> None:
        async def task(n: int) -> int:
            await asyncio.sleep(0.01 * (5 - n))
            return n

        results = await gather_strict([task(i) for i in range(5)])
        assert results == [0, 1, 2, 3, 4]

    async def test_invalid_max_concurrency_raises(self) -> None:
        with pytest.raises(ValueError, match="max_concurrency must be >= 1"):
            await gather_strict([], max_concurrency=0)


# ---------------------------------------------------------------------------
# ConvergenceDetector
# ---------------------------------------------------------------------------


class TestConvergenceDetector:
    def test_invalid_delta_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match=r"delta_threshold must be >= 0\.0"):
            ConvergenceDetector(delta_threshold=-0.1)

    def test_invalid_patience_raises(self) -> None:
        with pytest.raises(ValueError, match="patience must be >= 1"):
            ConvergenceDetector(patience=0)

    def test_invalid_score_threshold_raises(self) -> None:
        with pytest.raises(ValueError, match="score_threshold must be in"):
            ConvergenceDetector(score_threshold=1.1)

    def test_nan_score_raises_value_error(self) -> None:
        cd = ConvergenceDetector()
        with pytest.raises(ValueError, match="Invalid score"):
            cd.should_stop(float("nan"))

    def test_score_below_zero_raises_value_error(self) -> None:
        cd = ConvergenceDetector()
        with pytest.raises(ValueError, match="Invalid score"):
            cd.should_stop(-0.001)

    def test_score_above_one_raises_value_error(self) -> None:
        cd = ConvergenceDetector()
        with pytest.raises(ValueError, match="Invalid score"):
            cd.should_stop(1.001)

    def test_score_zero_is_valid(self) -> None:
        cd = ConvergenceDetector()
        assert cd.should_stop(0.0) is False

    def test_score_one_is_valid(self) -> None:
        # 1.0 meets any score_threshold of 1.0
        cd2 = ConvergenceDetector(score_threshold=1.0)
        assert cd2.should_stop(1.0) is True

    def test_meets_score_threshold_returns_true(self) -> None:
        cd = ConvergenceDetector(score_threshold=0.9)
        assert cd.should_stop(0.9) is True

    def test_exceeds_score_threshold_returns_true(self) -> None:
        cd = ConvergenceDetector(score_threshold=0.8)
        assert cd.should_stop(0.95) is True

    def test_below_score_threshold_returns_false(self) -> None:
        cd = ConvergenceDetector(score_threshold=0.9)
        assert cd.should_stop(0.7) is False

    def test_stale_delta_for_patience_iterations_returns_true(self) -> None:
        cd = ConvergenceDetector(delta_threshold=0.01, patience=3)
        cd.should_stop(0.5)  # seed
        cd.should_stop(0.505)  # delta=0.005 < 0.01 → stale_count=1
        cd.should_stop(0.505)  # delta=0.0 < 0.01 → stale_count=2
        result = cd.should_stop(0.505)  # stale_count=3 → converged
        assert result is True

    def test_improving_scores_not_converged(self) -> None:
        cd = ConvergenceDetector(delta_threshold=0.01, patience=3)
        assert cd.should_stop(0.5) is False
        assert cd.should_stop(0.6) is False  # delta=0.1 → reset stale
        assert cd.should_stop(0.7) is False  # delta=0.1 → reset stale
        assert cd.should_stop(0.8) is False  # delta=0.1 → reset stale

    def test_reset_clears_state(self) -> None:
        cd = ConvergenceDetector(delta_threshold=0.01, patience=3)
        cd.should_stop(0.5)
        cd.should_stop(0.505)
        cd.should_stop(0.505)
        cd.reset()
        # After reset, stale count is cleared, should need patience iters again
        cd.should_stop(0.5)
        cd.should_stop(0.505)
        result = cd.should_stop(0.505)  # only stale_count=2, not yet 3
        assert result is False

    def test_first_score_never_converges(self) -> None:
        cd = ConvergenceDetector(patience=1)
        # First call — no history to compare delta against
        assert cd.should_stop(0.5) is False

    def test_stale_count_resets_on_improvement(self) -> None:
        cd = ConvergenceDetector(delta_threshold=0.01, patience=3)
        cd.should_stop(0.5)
        cd.should_stop(0.505)  # stale_count=1
        cd.should_stop(0.505)  # stale_count=2
        cd.should_stop(0.6)  # improvement → stale_count resets to 0
        cd.should_stop(0.605)  # stale_count=1
        result = cd.should_stop(0.605)  # stale_count=2, not yet 3
        assert result is False

    def test_convergence_patience_one(self) -> None:
        cd = ConvergenceDetector(patience=1, delta_threshold=0.01)
        cd.should_stop(0.5)  # seed — no delta yet
        result = cd.should_stop(0.5)  # delta=0.0 < 0.01 → stale_count=1 == patience
        assert result is True

    def test_convergence_delta_zero(self) -> None:
        """delta_threshold=0.0 treats any exact repeat as stale (delta <= 0.0)."""
        cd = ConvergenceDetector(delta_threshold=0.0, patience=1)
        cd.should_stop(0.5)  # seed
        # delta=0.0 (exact repeat) satisfies delta <= 0.0 → stale_count becomes 1
        # patience=1 → should_stop returns True
        result = cd.should_stop(0.5)
        assert result is True

    def test_convergence_oscillating_never_converges(self) -> None:
        cd = ConvergenceDetector(delta_threshold=0.01, patience=3)
        scores = [0.3, 0.9, 0.3, 0.9]
        for score in scores:
            result = cd.should_stop(score)
        # Large deltas (0.6) reset stale_count each iteration — never converges
        assert result is False

    def test_convergence_threshold_exactly_at_boundary(self) -> None:
        cd_hit = ConvergenceDetector(score_threshold=0.8)
        assert cd_hit.should_stop(0.8) is True

        cd_miss = ConvergenceDetector(score_threshold=0.8)
        assert cd_miss.should_stop(0.7999) is False

    def test_convergence_reset_clears_stale_count(self) -> None:
        cd = ConvergenceDetector(delta_threshold=0.01, patience=3)
        # Build up stale_count to 2 (just below patience=3)
        cd.should_stop(0.5)  # seed
        cd.should_stop(0.505)  # stale_count=1
        cd.should_stop(0.505)  # stale_count=2
        cd.reset()
        # After reset, stale_count is 0 — need patience iters again to converge
        cd.should_stop(0.5)  # seed again
        result = cd.should_stop(0.505)  # stale_count=1, not yet 3
        assert result is False

    def test_convergence_single_score_never_converges(self) -> None:
        cd = ConvergenceDetector(patience=1, delta_threshold=0.0)
        # Single call: no previous score to compute delta → can't be stale
        result = cd.should_stop(0.5)
        assert result is False


@pytest.mark.parametrize("invalid_score", [-0.001, 1.001, float("nan"), -1.0, 2.0])
def test_convergence_rejects_invalid_scores(invalid_score: float) -> None:
    cd = ConvergenceDetector()
    with pytest.raises(ValueError, match="Invalid score"):
        cd.should_stop(invalid_score)


@pytest.mark.parametrize("valid_score", [0.0, 0.001, 0.5, 0.999, 1.0])
def test_convergence_accepts_boundary_scores(valid_score: float) -> None:
    cd = ConvergenceDetector()
    # Should not raise for any valid boundary score
    cd.should_stop(valid_score)


# ---------------------------------------------------------------------------
# extract_json
# ---------------------------------------------------------------------------


class TestExtractJson:
    def test_valid_json_string(self) -> None:
        result = extract_json('{"key": "value"}')
        assert result == {"key": "value"}

    def test_valid_json_with_whitespace(self) -> None:
        result = extract_json('  {"key": 42}  ')
        assert result == {"key": 42}

    def test_json_in_markdown_fences(self) -> None:
        text = '```json\n{"answer": "yes"}\n```'
        result = extract_json(text)
        assert result == {"answer": "yes"}

    def test_json_in_generic_code_fence(self) -> None:
        text = '```\n{"answer": "yes"}\n```'
        result = extract_json(text)
        assert result == {"answer": "yes"}

    def test_json_with_surrounding_text(self) -> None:
        text = 'Here is the result: {"score": 8, "reason": "good"} end.'
        result = extract_json(text)
        assert result == {"score": 8, "reason": "good"}

    def test_nested_json(self) -> None:
        text = 'Thinking... {"outer": {"inner": [1, 2, 3]}} done.'
        result = extract_json(text)
        assert result == {"outer": {"inner": [1, 2, 3]}}

    def test_json_array(self) -> None:
        result = extract_json("[1, 2, 3]")
        assert result == [1, 2, 3]

    def test_json_array_in_text(self) -> None:
        text = 'The list is: [{"a": 1}, {"b": 2}] thank you.'
        result = extract_json(text)
        assert result == [{"a": 1}, {"b": 2}]

    def test_no_json_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            extract_json("No JSON here at all.")

    def test_invalid_json_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            extract_json("{not valid json}")

    def test_empty_string_raises_value_error(self) -> None:
        with pytest.raises(ValueError):
            extract_json("")

    def test_deeply_nested_json(self) -> None:
        data: dict[str, Any] = {"a": {"b": {"c": {"d": 1}}}}
        import json

        text = f"result: {json.dumps(data)}"
        result = extract_json(text)
        assert result == data

    def test_json_with_escaped_quotes_in_string(self) -> None:
        text = '{"message": "say \\"hello\\" now"}'
        result = extract_json(text)
        assert result == {"message": 'say "hello" now'}

    def test_markdown_fence_with_extra_text_before(self) -> None:
        text = 'Here is my JSON:\n```json\n{"x": 1}\n```\nDone.'
        result = extract_json(text)
        assert result == {"x": 1}

    def test_unterminated_fence_falls_back_to_balanced(self) -> None:
        # Opening fence with no closing ``` must still recover the JSON via
        # balanced extraction (and must not hang).
        result = extract_json('```json\n{"a": 1}')
        assert result == {"a": 1}

    def test_unterminated_fence_large_input_is_linear(self) -> None:
        # Regression guard for the ReDoS hotspot (python:S5852): an unterminated
        # fence over a large whitespace run used to trigger polynomial regex
        # backtracking. The str.find-based scan is linear, so this completes
        # near-instantly; the generous bound only catches a backtracking
        # regression, not normal timing jitter.
        import time

        text = "```json" + " " * 2_000_000  # unterminated fence, no JSON
        start = time.perf_counter()
        with pytest.raises(ValueError):
            extract_json(text)
        assert time.perf_counter() - start < 2.0

    def test_skips_invalid_braces_before_valid_json(self) -> None:
        # A balanced-but-invalid brace block (e.g. a format hint) before the
        # real JSON must be skipped, not cause a hard failure.
        text = 'Use the format {key: value}. Here is the data: {"a": 1}'
        result = extract_json(text)
        assert result == {"a": 1}

    def test_unclosed_opener_does_not_hide_later_object(self) -> None:
        # EK-02: "Step [1 of 2: ..." opens a bracket that never closes. The
        # object after it is still balanced and must be found.
        assert extract_json('Step [1 of 2: {"a": 1}') == {"a": 1}

    def test_unclosed_opener_before_valid_array(self) -> None:
        assert extract_json("Step [1 of 2: [3, 4]") == [3, 4]

    def test_leading_citation_does_not_beat_later_object(self) -> None:
        text = 'See [1] for details: {"answer": 2}'
        assert extract_json(text) == {"answer": 2}

    def test_scalar_list_alone_is_still_returned(self) -> None:
        # With no object after it, the bracketed list is the best answer.
        assert extract_json("See [1] for details.") == [1]
        assert extract_json("Scores: [1, 2, 3]") == [1, 2, 3]

    def test_top_level_list_response_is_returned(self) -> None:
        assert extract_json("[1, 2, 3]") == [1, 2, 3]

    def test_first_container_list_still_wins(self) -> None:
        # Only a list of bare scalars yields to a later object.
        text = '[{"a": 1}] then {"b": 2}'
        assert extract_json(text) == [{"a": 1}]

    def test_fence_takes_precedence_over_leading_citation(self) -> None:
        text = 'See [1]. Step [2 of 3:\n```json\n{"a": 1}\n```\n{"b": 2}'
        assert extract_json(text) == {"a": 1}

    def test_many_unclosed_openers_scan_is_linear(self) -> None:
        import time

        text = "[" * 50_000 + ' {"a": 1}'
        start = time.perf_counter()
        assert extract_json(text) == {"a": 1}
        assert time.perf_counter() - start < 2.0

    @staticmethod
    def _count_opener_scan(monkeypatch: pytest.MonkeyPatch) -> list[int]:
        """Count the characters ``_OpenerCursor`` reads through ``str.find``.

        The cursor searches each opener kind forward only and never re-reads
        text it has passed, so one scan reads at most ``2 * len(text)``
        characters, one pass per opener kind. A suffix search per candidate
        reads about ``len(text) ** 2 / 2``. Counting replaces a wall-clock
        bound, which failed under CI's coverage tracing.
        """
        scanned = [0]

        class _CountingText(str):
            def find(self, sub: str, start: int = 0) -> int:  # type: ignore[override]
                index = str.find(self, sub, start)
                scanned[0] += (len(self) if index == -1 else index + 1) - start
                return index

        original_init = json_extraction._OpenerCursor.__init__

        def counting_init(cursor: Any, text: str) -> None:
            original_init(cursor, _CountingText(text))

        monkeypatch.setattr(json_extraction._OpenerCursor, "__init__", counting_init)
        return scanned

    def test_many_scalar_lists_without_object_is_linear(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Each completed ``[1]`` is kept only as a fallback, so the scan goes on;
        # a suffix search for ``{`` per list would make this quadratic.
        scanned = self._count_opener_scan(monkeypatch)
        text = "See " + "[1] " * 20_000
        assert extract_json(text) == [1]
        assert 0 < scanned[0] <= 2 * len(text)

    def test_many_scalar_lists_then_object_is_linear(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        scanned = self._count_opener_scan(monkeypatch)
        text = "See " + "[1] " * 20_000 + '{"a": 1}'
        assert extract_json(text) == {"a": 1}
        assert 0 < scanned[0] <= 2 * len(text)


# ---------------------------------------------------------------------------
# _truncate (react_loop utility)
# ---------------------------------------------------------------------------


class TestTruncate:
    def test_short_text_unchanged(self) -> None:
        from executionkit.patterns.react_loop import _truncate

        assert _truncate("hello", 100) == "hello"

    def test_exact_length_unchanged(self) -> None:
        from executionkit.patterns.react_loop import _truncate

        text = "a" * 100
        assert _truncate(text, 100) == text

    def test_truncated_result_fits_within_max_chars(self) -> None:
        from executionkit.patterns.react_loop import _truncate

        long_text = "x" * 200
        result = _truncate(long_text, 100)
        assert len(result) <= 100

    def test_truncated_result_ends_with_marker(self) -> None:
        from executionkit.patterns.react_loop import _truncate

        result = _truncate("x" * 200, 100)
        assert result.endswith("\n[truncated]")
