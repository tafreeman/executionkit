"""Cost tracking for LLM calls.

``CostTracker`` accumulates token usage across multiple LLM calls and
produces a ``TokenUsage`` snapshot on demand.

Concurrency model
-----------------
``CostTracker`` is **NOT thread-safe**.  Its counters are plain Python
``int`` attributes with no locking.  Under ``threading``, multiple threads
can race past budget checks and cause the budget to be overshot.

For asyncio (cooperative scheduling), ``CostTracker`` is safe **only when
the budget check and the subsequent ``reserve_call()`` execute within the
same synchronous run-segment** — i.e. without an ``await`` between them.
:func:`~executionkit.patterns.base.checked_complete` upholds this invariant
by design (see that function's ``_before_attempt`` closure): the check and
``reserve_call()`` are co-located with no ``await`` between them, so no
other coroutine can be scheduled between the two operations.

If this code is ever refactored to insert an ``await`` between
``_check_budget`` and ``reserve_call()``, the budget guarantee breaks.  A
CI test in ``tests/patterns/test_patterns_common.py``
(``test_no_await_between_check_and_reserve``) uses ``inspect.getsource`` to
assert this invariant is preserved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from executionkit.types import TokenUsage

if TYPE_CHECKING:
    from executionkit.protocols import LLMResponse


def estimate_cost(
    usage: TokenUsage,
    *,
    input_rate: float,
    output_rate: float,
    cached_input_rate: float | None = None,
    cache_write_rate: float | None = None,
) -> float:
    """Estimate the dollar cost of a :class:`~executionkit.types.TokenUsage` snapshot.

    ExecutionKit ships **no price table** — rates change and differ by account
    tier.  Pass per-token rates from your provider's pricing page.

    Args:
        usage: Token-usage snapshot (e.g. from :meth:`CostTracker.to_usage`).
        input_rate: Cost per *input* token (e.g. ``3e-6`` for $3 per million).
            Assumed non-negative and finite; no validation is performed.
        output_rate: Cost per *output* token (e.g. ``15e-6`` for $15 per million).
            Assumed non-negative and finite; no validation is performed.
        cached_input_rate: Optional cost per *cached input* (cache-read) token.
            Defaults to ``input_rate`` when omitted.
        cache_write_rate: Optional cost per *cache-write* (cache-creation) token.
            Defaults to ``input_rate`` when omitted.

    Returns:
        Estimated cost in the same currency unit as the supplied rates.

    Example::

        tracker = CostTracker()
        # … run some patterns …
        cost = estimate_cost(tracker.to_usage(), input_rate=3e-6, output_rate=15e-6)
        print(f"Estimated cost: ${cost:.4f}")
    """
    effective_cached_rate = (
        input_rate if cached_input_rate is None else cached_input_rate
    )
    effective_write_rate = input_rate if cache_write_rate is None else cache_write_rate
    uncached_input = max(
        usage.input_tokens - usage.cached_input_tokens - usage.cache_write_tokens, 0
    )
    return (
        uncached_input * input_rate
        + usage.cached_input_tokens * effective_cached_rate
        + usage.cache_write_tokens * effective_write_rate
        + usage.output_tokens * output_rate
    )


class CostTracker:
    """Mutable accumulator for token and call counts."""

    def __init__(self) -> None:
        self._input: int = 0
        self._output: int = 0
        self._calls: int = 0
        self._cached_input: int = 0
        self._cache_write: int = 0
        self._reasoning: int = 0

    def record(self, response: LLMResponse) -> None:
        """Record usage from a single LLM response."""
        self._input += response.input_tokens
        self._output += response.output_tokens
        self._cached_input += response.cached_input_tokens
        self._cache_write += response.cache_write_tokens
        self._reasoning += response.reasoning_tokens
        self._calls += 1

    def reserve_call(self) -> None:
        """Reserve a call slot before dispatching (for budget-safe accounting).

        Called by :func:`~executionkit.patterns.base.checked_complete` before
        awaiting the provider call.  Reservations intentionally count every
        wire attempt, including failed attempts, so call budgets cap retries
        as well as successes.

        **Concurrency contract**: this method must be called in the same
        synchronous run-segment as the preceding budget check — with no
        ``await`` between them — to prevent concurrent asyncio coroutines
        from racing past the check.  See module-level docstring for details.
        This guarantee does NOT hold under threading.
        """
        self._calls += 1

    def record_without_call(self, response: LLMResponse) -> None:
        """Record token usage from a response without incrementing the call counter.

        Used by :func:`~executionkit.patterns.base.checked_complete` because
        :meth:`reserve_call` (called from ``_before_attempt``) pre-increments
        ``_calls`` before the ``await`` to uphold the asyncio concurrency
        contract described in the module-level docstring.  Token totals are
        therefore recorded here, after the provider returns, without a second
        increment to the call counter.
        """
        self._input += response.input_tokens
        self._output += response.output_tokens
        self._cached_input += response.cached_input_tokens
        self._cache_write += response.cache_write_tokens
        self._reasoning += response.reasoning_tokens

    @property
    def call_count(self) -> int:
        """Number of LLM calls recorded so far."""
        return self._calls

    def add_usage(self, usage: TokenUsage) -> None:
        """Add pre-computed usage to the tracker (e.g. from a pattern result).

        Use this instead of accessing private fields directly.
        """
        self._input += usage.input_tokens
        self._output += usage.output_tokens
        self._calls += usage.llm_calls
        self._cached_input += usage.cached_input_tokens
        self._cache_write += usage.cache_write_tokens
        self._reasoning += usage.reasoning_tokens

    @property
    def total_tokens(self) -> int:
        """Total input + output tokens recorded so far."""
        return self._input + self._output

    def to_usage(self) -> TokenUsage:
        """Return an immutable snapshot of accumulated usage."""
        return TokenUsage(
            input_tokens=self._input,
            output_tokens=self._output,
            llm_calls=self._calls,
            cached_input_tokens=self._cached_input,
            cache_write_tokens=self._cache_write,
            reasoning_tokens=self._reasoning,
        )

    def snapshot(self) -> TokenUsage:
        """Return current totals as an immutable snapshot without mutating state.

        Equivalent to :meth:`to_usage`; provided as the public, intention-revealing
        name for callers that capture point-in-time deltas (e.g. per-step cost
        attribution or loop checkpoint state).  Calling it never advances any
        counter, so two consecutive snapshots with no intervening ``record`` are
        equal.
        """
        return self.to_usage()
