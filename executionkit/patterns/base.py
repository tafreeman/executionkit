"""Shared pattern lifecycle layer: budget-checked completion and score validation."""

from __future__ import annotations

import logging
import math
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from executionkit.cost import CostTracker

from executionkit.engine.retry import DEFAULT_RETRY, RetryConfig, with_retry
from executionkit.errors import BudgetExhaustedError
from executionkit.observability import TraceCallback, TraceEvent, emit_trace
from executionkit.patterns._accounting import (
    _BUDGET_FIELD_LABELS,
    _error_payload,
    _requested_model,
    _utc_now_iso,
    attach_tracker_cost_to_error,
    build_call_end_payload,
    build_call_start_payload,
)
from executionkit.patterns._accounting import (
    BUDGET_EXHAUSTED_SENTINEL as BUDGET_EXHAUSTED_SENTINEL,
)
from executionkit.patterns._accounting import (
    _check_budget as _check_budget,
)
from executionkit.patterns._accounting import (
    _note_truncation as _note_truncation,
)
from executionkit.patterns._accounting import (
    add_usage_on_error as add_usage_on_error,
)
from executionkit.patterns._accounting import (
    report_usage_on_error as report_usage_on_error,
)
from executionkit.patterns._checkpoint import run_checkpoint as run_checkpoint
from executionkit.protocols import LLMProvider, LLMResponse, StreamingProvider
from executionkit.types import StreamingPatternResult, TokenUsage


def validate_score(score: float) -> float:
    """Validate an evaluator score is in [0.0, 1.0] and not NaN.

    Args:
        score: The score to validate.

    Returns:
        The validated score (unchanged).

    Raises:
        ValueError: If the score is NaN or outside [0.0, 1.0].
    """
    if math.isnan(score) or not (0.0 <= score <= 1.0):
        raise ValueError(f"Invalid evaluator score: {score}")
    return score


async def checked_complete(
    provider: LLMProvider,
    messages: Sequence[dict[str, Any]],
    tracker: CostTracker,
    budget: TokenUsage | None,
    retry: RetryConfig | None,
    trace: TraceCallback | None = None,
    **kwargs: Any,
) -> LLMResponse:
    """Budget check, retry-wrapped ``complete()``, and usage recording.

    **Concurrency model**: the budget check and ``reserve_call()`` in
    ``_before_attempt`` are a *no-await critical section* — there is
    deliberately no ``await`` between ``_check_budget`` and
    ``tracker.reserve_call()``.  Under cooperative asyncio scheduling this
    means no other coroutine can be scheduled between the check and the
    reservation, so concurrent coroutines sharing the same ``CostTracker``
    cannot both pass the budget check before either has incremented the
    counter.

    Args:
        provider: LLM provider to call.
        messages: Chat messages to send.
        tracker: Cost tracker to record usage.
        budget: Optional token/call budget. ``None`` means unlimited.
        retry: Retry configuration. Uses ``DEFAULT_RETRY`` if ``None``.
        trace: Optional structured trace callback.
        **kwargs: Additional arguments forwarded to ``provider.complete()``.

    Returns:
        The LLM response.

    Raises:
        BudgetExhaustedError: If the budget has been exceeded before the call.
        asyncio.CancelledError: Always propagated (via ``with_retry``).
    """
    call_id = uuid4().hex
    requested_model = _requested_model(kwargs)
    started_at = _utc_now_iso()
    started_monotonic = time.monotonic()
    attempts = 0
    attempt_id: str | None = None

    async def _before_attempt(attempt: int) -> None:
        nonlocal attempts, attempt_id
        # ---- no-await critical section: check then reserve ----
        # Guarded by tests/patterns/test_patterns_common.py
        # (test_no_await_between_check_and_reserve).
        if budget is not None:
            current = tracker.to_usage()
            if attempt == 1:
                _check_budget(
                    budget,
                    current,
                    tuple(_BUDGET_FIELD_LABELS),
                    sentinel_suffix="(forwarded from pipe)",
                    exceeded_suffix="before dispatch",
                )
            else:
                _check_budget(
                    budget,
                    current,
                    ("llm_calls",),
                    sentinel_suffix="before retry (forwarded from pipe)",
                    exceeded_suffix="before retry dispatch",
                )
        tracker.reserve_call()
        # ---- end critical section ----
        attempts = attempt
        attempt_id = uuid4().hex
        await emit_trace(
            trace,
            TraceEvent.create(
                "llm_call_start",
                build_call_start_payload(
                    call_id=call_id,
                    attempt_id=attempt_id,
                    attempt=attempt,
                    requested_model=requested_model,
                    started_at=_utc_now_iso(),
                    tracker=tracker,
                ),
            ),
        )

    try:
        response = await with_retry(
            provider.complete,
            retry or DEFAULT_RETRY,
            messages,
            _before_attempt=_before_attempt,
            **kwargs,
        )
    except Exception as exc:
        attach_tracker_cost_to_error(exc, tracker)
        await emit_trace(
            trace,
            TraceEvent.create(
                "llm_call_error",
                _error_payload(
                    exc,
                    call_id=call_id,
                    attempt_id=attempt_id,
                    attempts=attempts,
                    requested_model=requested_model,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    tracker=tracker,
                ),
            ),
        )
        raise
    tracker.record_without_call(response)
    await emit_trace(
        trace,
        TraceEvent.create(
            "llm_call_end",
            build_call_end_payload(
                response,
                call_id=call_id,
                attempt_id=attempt_id,
                attempts=attempts,
                requested_model=requested_model,
                started_at=started_at,
                started_monotonic=started_monotonic,
                tracker=tracker,
            ),
        ),
    )
    return response


async def checked_stream(
    provider: StreamingProvider,
    messages: Sequence[dict[str, Any]],
    tracker: CostTracker,
    budget: TokenUsage | None,
    retry: RetryConfig | None,
    trace: TraceCallback | None = None,
    *,
    response_sink: list[LLMResponse] | None = None,
    **kwargs: Any,
) -> StreamingPatternResult:
    """Budget-checked, trace-instrumented streaming completion.

    Parallel to :func:`checked_complete`, but yields live text deltas instead
    of returning a single response.  Retry is **not** supported for streaming —
    a partial stream cannot be replayed — so a non-``None`` *retry* is logged
    and ignored.
    """
    if retry is not None:
        logging.getLogger(__name__).warning(
            "retry is not supported for streaming and will be ignored "
            "(a partial stream cannot be replayed)."
        )

    call_id = uuid4().hex
    attempt_id = uuid4().hex
    requested_model = _requested_model(kwargs)
    started_at = _utc_now_iso()
    started_monotonic = time.monotonic()

    # ---- no-await critical section: check then reserve ----
    # Guarded by tests/patterns/test_patterns_common.py
    # (test_no_await_between_check_and_reserve_stream).
    budget_error: BudgetExhaustedError | None = None
    if budget is not None:
        try:
            _check_budget(
                budget,
                tracker.to_usage(),
                tuple(_BUDGET_FIELD_LABELS),
                sentinel_suffix="(forwarded from pipe)",
                exceeded_suffix="before dispatch",
            )
        except BudgetExhaustedError as exc:
            budget_error = exc
    if budget_error is None:
        tracker.reserve_call()
    # ---- end critical section ----
    if budget_error is not None:
        await emit_trace(
            trace,
            TraceEvent.create(
                "llm_call_error",
                _error_payload(
                    budget_error,
                    call_id=call_id,
                    attempt_id=attempt_id,
                    attempts=0,
                    requested_model=requested_model,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    tracker=tracker,
                    streaming=True,
                ),
            ),
        )
        raise budget_error
    await emit_trace(
        trace,
        TraceEvent.create(
            "llm_call_start",
            build_call_start_payload(
                call_id=call_id,
                attempt_id=attempt_id,
                attempt=1,
                requested_model=requested_model,
                started_at=started_at,
                tracker=tracker,
                streaming=True,
            ),
        ),
    )

    usage_sink: list[LLMResponse] = []
    raw_stream = provider.stream(messages, usage_sink=usage_sink, **kwargs)

    async def _tracked_stream() -> AsyncIterator[str]:
        try:
            async for delta in raw_stream:
                yield delta
        except Exception as exc:
            attach_tracker_cost_to_error(exc, tracker)
            await emit_trace(
                trace,
                TraceEvent.create(
                    "llm_call_error",
                    _error_payload(
                        exc,
                        call_id=call_id,
                        attempt_id=attempt_id,
                        attempts=1,
                        requested_model=requested_model,
                        started_at=started_at,
                        started_monotonic=started_monotonic,
                        tracker=tracker,
                        streaming=True,
                    ),
                ),
            )
            raise
        response = usage_sink[-1] if usage_sink else LLMResponse(content="")
        if response_sink is not None:
            response_sink.append(response)
        tracker.record_without_call(response)
        await emit_trace(
            trace,
            TraceEvent.create(
                "llm_call_end",
                build_call_end_payload(
                    response,
                    call_id=call_id,
                    attempt_id=attempt_id,
                    attempts=1,
                    requested_model=requested_model,
                    started_at=started_at,
                    started_monotonic=started_monotonic,
                    tracker=tracker,
                    streaming=True,
                ),
            ),
        )

    return StreamingPatternResult(
        text_stream=_tracked_stream(),
        metadata=MappingProxyType({"streaming": True}),
        _usage_source=tracker.to_usage,
    )


class _TrackedProvider:
    """Wraps an ``LLMProvider`` to auto-apply budget, retry, and truncation tracking.

    No ExecutionKit pattern uses this class; it exists for an external consumer:
    agentic-runtime-platform (ARP) imports
    ``executionkit.patterns.base._TrackedProvider``.
    ``tests/test_arp_consumer_contract.py`` guards its import path, constructor
    signature, and ``complete()`` signature.
    """

    def __init__(
        self,
        provider: LLMProvider,
        tracker: CostTracker,
        metadata: dict[str, Any],
        *,
        budget: TokenUsage | None,
        retry: RetryConfig | None,
        context: str,
    ) -> None:
        self._provider = provider
        self._tracker = tracker
        self._metadata = metadata
        self._budget = budget
        self._retry = retry
        self._context = context

    @property
    def supports_tools(self) -> bool:
        """Report the wrapped provider's tool support."""
        return getattr(self._provider, "supports_tools", False)

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """Delegate to ``checked_complete`` and call ``_note_truncation``."""
        response = await checked_complete(
            self._provider,
            messages,
            self._tracker,
            self._budget,
            self._retry,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            **kwargs,
        )
        _note_truncation(response, self._metadata, self._context)
        return response
