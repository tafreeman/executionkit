"""Tests for the TokenBucket adaptive rate-limit strategy (Item D).

The limiter is tested by what a caller sees: how many ``acquire()`` calls get
through in a window of time. The ``fake_clock`` fixture runs it on virtual
time, so the counts are exact.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from executionkit.engine import retry as retry_module
from executionkit.engine.rate_bucket import TokenBucket
from executionkit.engine.retry import RetryConfig, with_retry
from executionkit.provider import ProviderError, RateLimitError

if TYPE_CHECKING:
    from tests.conftest import FakeClock

# Powers of two, so refill arithmetic on the fake clock has no rounding error.
_RATE = 4.0
_CAPACITY = 8.0
_BURST = int(_CAPACITY)


async def _admitted_within(bucket: TokenBucket, clock: FakeClock, window: float) -> int:
    """Count the ``acquire()`` calls that complete in the next *window* seconds."""
    deadline = clock.now + window
    # A limiter that never waits never moves the clock, so bound the loop.
    ceiling = int(bucket.capacity + window * bucket.rate) * 2 + 10
    for admitted in range(ceiling):
        await bucket.acquire()
        if clock.now > deadline:
            return admitted
    return ceiling


async def _exhaust(bucket: TokenBucket, calls: int = _BURST) -> None:
    for _ in range(calls):
        await bucket.acquire()


# ---------------------------------------------------------------------------
# refill: calls admitted per window of time
# ---------------------------------------------------------------------------


async def test_full_bucket_admits_exactly_the_burst_at_once(
    fake_clock: FakeClock,
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    assert await _admitted_within(bucket, fake_clock, 0.0) == _BURST


async def test_sustained_calls_are_limited_to_rate(fake_clock: FakeClock) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    window = 10.0
    expected = _BURST + int(_RATE * window)
    assert await _admitted_within(bucket, fake_clock, window) == expected


async def test_idle_time_refills_at_rate(fake_clock: FakeClock) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    await _exhaust(bucket)
    fake_clock.now += 1.0
    assert await _admitted_within(bucket, fake_clock, 0.0) == int(_RATE)


async def test_long_idle_refills_no_further_than_capacity(
    fake_clock: FakeClock,
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    await _exhaust(bucket)
    fake_clock.now += 100.0
    assert await _admitted_within(bucket, fake_clock, 0.0) == _BURST


async def test_empty_bucket_waits_only_for_the_missing_fraction(
    fake_clock: FakeClock,
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    await _exhaust(bucket)
    fake_clock.now += 0.125  # half a token at 4 per second
    started = fake_clock.now
    await bucket.acquire()
    assert fake_clock.now - started == 0.125


# ---------------------------------------------------------------------------
# drain: Retry-After penalty
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("retry_after", [0.5, 5.0])
async def test_drain_admits_nothing_before_retry_after(
    fake_clock: FakeClock, retry_after: float
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    bucket.drain(retry_after)
    assert await _admitted_within(bucket, fake_clock, retry_after - 0.125) == 0


async def test_shorter_drain_does_not_cut_a_longer_penalty_short(
    fake_clock: FakeClock,
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    bucket.drain(5.0)
    bucket.drain(1.0)
    assert await _admitted_within(bucket, fake_clock, 4.875) == 0


async def test_drain_removes_the_tokens_the_cooldown_would_refill(
    fake_clock: FakeClock,
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    await _exhaust(bucket, 4)  # four tokens left
    bucket.drain(1.0)
    assert await _admitted_within(bucket, fake_clock, 1.0) == 4


async def test_drain_larger_than_the_balance_leaves_no_debt(
    fake_clock: FakeClock,
) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    await _exhaust(bucket)
    bucket.drain(10.0)
    assert await _admitted_within(bucket, fake_clock, 10.0) == _BURST


async def test_drain_does_not_credit_time_before_it(fake_clock: FakeClock) -> None:
    bucket = TokenBucket(rate=_RATE, capacity=_CAPACITY)
    await _exhaust(bucket)
    fake_clock.now += 1.0
    bucket.drain(1.0)
    assert await _admitted_within(bucket, fake_clock, 1.0) == int(_RATE)


# ---------------------------------------------------------------------------
# the limit itself, for any sequence of calls
# ---------------------------------------------------------------------------

# Rates are powers of two and every other number is a multiple of 1/16, so the
# bucket's arithmetic has no rounding error and the limit is compared exactly.
_SECONDS = st.integers(min_value=0, max_value=64).map(lambda n: n / 16)
_STEPS = st.lists(
    st.one_of(
        st.just(("acquire", 0.0)),
        st.tuples(st.sampled_from(["idle", "drain"]), _SECONDS),
    ),
    max_size=40,
)


# Settings as in test_properties.py. The examples share one clock on purpose: it
# only moves forward, and each example compares times from its own bucket only.
@settings(
    derandomize=True,
    database=None,
    deadline=None,
    max_examples=200,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    rate=st.integers(min_value=-3, max_value=4).map(lambda n: 2.0**n),
    capacity=st.integers(min_value=16, max_value=96).map(lambda n: n / 16),
    steps=_STEPS,
)
async def test_never_admits_more_than_capacity_plus_rate_times_elapsed(
    fake_clock: FakeClock,
    rate: float,
    capacity: float,
    steps: list[tuple[str, float]],
) -> None:
    """The limit holds from any admitted call to any later one, not only overall.

    Checking only the total would miss a bucket that saves up more than
    ``capacity`` while idle, because the idle time raises the total's limit too.
    """
    fake_clock.sleeps.clear()
    bucket = TokenBucket(rate=rate, capacity=capacity)
    admitted_at: list[float] = []
    for action, seconds in steps:
        if action == "idle":
            fake_clock.now += seconds
        elif action == "drain":
            bucket.drain(seconds)
        else:
            await bucket.acquire()
            admitted_at.append(fake_clock.now)

    for first, start in enumerate(admitted_at):
        for admitted, end in enumerate(admitted_at[first:], start=1):
            assert admitted <= capacity + rate * (end - start)


# ---------------------------------------------------------------------------
# with_retry integration
# ---------------------------------------------------------------------------


async def test_with_retry_calls_drain_on_rate_limit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _noop_sleep)

    bucket = TokenBucket(rate=100.0, capacity=100.0)
    drain_calls: list[float] = []

    def _spy_drain(seconds: float) -> None:
        drain_calls.append(seconds)

    async def _noop_acquire() -> None:
        return None

    monkeypatch.setattr(bucket, "drain", _spy_drain)
    monkeypatch.setattr(bucket, "acquire", _noop_acquire)

    calls = 0

    async def fn() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitError("limited", retry_after=2.0)
        return "ok"

    cfg = RetryConfig(max_retries=2, base_delay=0.0, rate_limit_strategy=bucket)
    result = await with_retry(fn, cfg)
    assert result == "ok"
    assert drain_calls == [2.0]


async def test_with_retry_calls_acquire_before_next_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _noop_sleep)

    bucket = TokenBucket(rate=100.0, capacity=100.0)
    events: list[str] = []

    async def _spy_acquire() -> None:
        events.append("acquire")

    def _noop_drain(seconds: float) -> None:
        return None

    monkeypatch.setattr(bucket, "acquire", _spy_acquire)
    monkeypatch.setattr(bucket, "drain", _noop_drain)

    calls = 0

    async def fn() -> str:
        nonlocal calls
        calls += 1
        events.append("attempt")
        if calls == 1:
            raise RateLimitError("limited", retry_after=1.0)
        return "ok"

    cfg = RetryConfig(max_retries=2, base_delay=0.0, rate_limit_strategy=bucket)
    result = await with_retry(fn, cfg)
    assert result == "ok"
    # acquire() runs immediately before every attempt
    assert events == ["acquire", "attempt", "acquire", "attempt"]


async def test_with_retry_unchanged_when_strategy_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(retry_module.asyncio, "sleep", _noop_sleep)

    calls = 0

    async def fn() -> str:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise ProviderError("transient")
        return "ok"

    cfg = RetryConfig(max_retries=3, base_delay=0.0)  # rate_limit_strategy is None
    result = await with_retry(fn, cfg)
    assert result == "ok"
    assert calls == 2
