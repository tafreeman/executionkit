"""Private usage rollup, budget checks, trace payloads, and error cost attribution."""

from __future__ import annotations

import time
import warnings
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from executionkit._redaction import _redact_sensitive
from executionkit.errors import (
    BudgetExhaustedError,
    ExecutionKitError,
    error_cost,
    set_error_cost,
)
from executionkit.observability import TRACE_SCHEMA_VERSION
from executionkit.protocols import (
    _extract_cache_write_tokens,
    _extract_cached_input_tokens,
    _extract_reasoning_tokens,
    _optional_usage_int,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from executionkit.cost import CostTracker
    from executionkit.protocols import LLMResponse
    from executionkit.types import TokenUsage

BUDGET_EXHAUSTED_SENTINEL: int = -1

# Maps TokenUsage field names to human-readable labels for error messages.
# Iterating over this dict with getattr() replaces per-field if-chains —
# the same pattern CPython's dataclasses.asdict() uses internally.
_BUDGET_FIELD_LABELS: dict[str, str] = {
    "llm_calls": "LLM call",
    "input_tokens": "Input token",
    "output_tokens": "Output token",
}


def _check_budget(
    budget: TokenUsage,
    current: TokenUsage,
    fields: tuple[str, ...],
    *,
    sentinel_suffix: str,
    exceeded_suffix: str,
) -> None:
    """Raise :exc:`BudgetExhaustedError` if any tracked field hits its limit.

    A value of ``BUDGET_EXHAUSTED_SENTINEL`` (-1) means the field was fully
    consumed by a prior ``pipe()`` step.
    """
    for field_name in fields:
        label = _BUDGET_FIELD_LABELS[field_name]
        limit = getattr(budget, field_name)
        if limit == BUDGET_EXHAUSTED_SENTINEL:
            raise BudgetExhaustedError(
                f"{label} budget exhausted {sentinel_suffix}",
                cost=current,
                metadata={"budget": budget},
            )
        if limit > 0 and getattr(current, field_name) >= limit:
            raise BudgetExhaustedError(
                f"{label} budget exhausted {exceeded_suffix}",
                cost=current,
                metadata={"budget": budget},
            )


@contextmanager
def report_usage_on_error(tracker: CostTracker) -> Iterator[None]:
    """Set ``cost`` on a library error or ``ExceptionGroup`` to *tracker*'s totals.

    For blocks whose LLM calls all record on *tracker*, so that a caller
    catching the error (``Kit``, ``pipe``) still sees the billed calls.
    """
    try:
        yield
    except (ExecutionKitError, ExceptionGroup) as exc:
        set_error_cost(exc, tracker.to_usage())
        raise


@contextmanager
def add_usage_on_error(tracker: CostTracker) -> Iterator[None]:
    """Add *tracker*'s totals to a library error raised by a user callback.

    The callback's error may already carry the cost of its own calls, which
    *tracker* never saw.
    """
    try:
        yield
    except (ExecutionKitError, ExceptionGroup) as exc:
        set_error_cost(exc, tracker.to_usage() + error_cost(exc))
        raise


def attach_tracker_cost_to_error(exc: Exception, tracker: CostTracker) -> None:
    """Attach *tracker*'s current usage to *exc* when it is a library error."""
    if isinstance(exc, ExecutionKitError):
        exc.cost = tracker.to_usage()


def _note_truncation(
    response: LLMResponse, metadata: dict[str, Any], context: str
) -> None:
    """Increment ``truncated_responses`` counter and emit a warning if truncated."""
    if not response.was_truncated:
        return
    metadata["truncated_responses"] = int(metadata.get("truncated_responses", 0)) + 1
    warnings.warn(
        f"{context} returned a truncated response "
        f"(finish_reason={response.finish_reason!r})",
        stacklevel=3,
    )


def _utc_now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(UTC).isoformat()


def _elapsed_ms(start_monotonic: float) -> float:
    """Return milliseconds elapsed since a ``time.monotonic()`` reading."""
    return (time.monotonic() - start_monotonic) * 1000.0


def _requested_model(kwargs: Mapping[str, Any]) -> str | None:
    """Return the explicitly requested ``model=`` kwarg, or ``None``."""
    model = kwargs.get("model")
    return model if isinstance(model, str) and model else None


def _served_model(response: LLMResponse) -> str | None:
    """Return the model the provider reports having served, when present."""
    raw = response.raw
    if isinstance(raw, Mapping):
        model = raw.get("model")
        if isinstance(model, str) and model:
            return model
    return None


def _response_usage(
    response: LLMResponse,
) -> tuple[int | None, int | None, int | None, int | None, int | None, bool]:
    """Return ``(input, output, cached_input, cache_write, reasoning, reported)``."""
    usage = response.usage
    cached_input = _extract_cached_input_tokens(usage)
    cache_write = _extract_cache_write_tokens(usage)
    reasoning = _extract_reasoning_tokens(usage)
    has_anthropic_cache = (
        _optional_usage_int(usage, "cache_read_input_tokens") is not None
        or cache_write is not None
    )
    has_input = (
        "input_tokens" in usage or "prompt_tokens" in usage or has_anthropic_cache
    )
    has_output = "output_tokens" in usage or "completion_tokens" in usage
    return (
        response.input_tokens if has_input else None,
        response.output_tokens if has_output else None,
        cached_input,
        cache_write,
        reasoning,
        bool(usage),
    )


def _tool_call_names(response: LLMResponse) -> list[dict[str, str]]:
    """Return tool-call names as small objects; arguments are never emitted."""
    return [{"name": call.name} for call in response.tool_calls]


def build_call_start_payload(
    *,
    call_id: str,
    attempt_id: str,
    attempt: int,
    requested_model: str | None,
    started_at: str,
    tracker: CostTracker,
    streaming: bool = False,
) -> dict[str, Any]:
    """Build the schema-v2 ``llm_call_start`` trace payload."""
    payload: dict[str, Any] = {
        "schema_version": TRACE_SCHEMA_VERSION,
        "call_id": call_id,
        "attempt_id": attempt_id,
        "attempt": attempt,
        "requested_model": requested_model,
        "started_at": started_at,
        "cost": tracker.to_usage(),
    }
    if streaming:
        payload["streaming"] = True
    return payload


def _error_payload(
    exc: Exception,
    *,
    call_id: str,
    attempt_id: str | None,
    attempts: int,
    requested_model: str | None,
    started_at: str,
    started_monotonic: float,
    tracker: CostTracker,
    streaming: bool = False,
) -> dict[str, Any]:
    """Build the schema-v2 ``llm_call_error`` payload for a failed call."""
    payload: dict[str, Any] = {
        "schema_version": TRACE_SCHEMA_VERSION,
        "call_id": call_id,
        "attempt_id": attempt_id,
        "attempts": attempts,
        "error_type": type(exc).__name__,
        "budget_exhausted": isinstance(exc, BudgetExhaustedError),
        "requested_model": requested_model,
        "started_at": started_at,
        "duration_ms": _elapsed_ms(started_monotonic),
        "cost": tracker.to_usage(),
    }
    if streaming:
        payload["streaming"] = True
    return payload


def build_call_end_payload(
    response: LLMResponse,
    *,
    call_id: str,
    attempt_id: str | None,
    attempts: int,
    requested_model: str | None,
    started_at: str,
    started_monotonic: float,
    tracker: CostTracker,
    streaming: bool = False,
) -> dict[str, Any]:
    """Build the schema-v2 ``llm_call_end`` trace payload for a completed call."""
    (
        input_tokens,
        output_tokens,
        cached_input_tokens,
        cache_write_tokens,
        reasoning_tokens,
        usage_reported,
    ) = _response_usage(response)
    payload: dict[str, Any] = {
        "schema_version": TRACE_SCHEMA_VERSION,
        "call_id": call_id,
        "attempt_id": attempt_id,
        "attempts": attempts,
        "retry_count": max(attempts - 1, 0),
        "requested_model": requested_model,
        "served_model": _served_model(response),
        "started_at": started_at,
        "duration_ms": _elapsed_ms(started_monotonic),
        "usage_reported": usage_reported,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_write_tokens": cache_write_tokens,
        "reasoning_tokens": reasoning_tokens,
        "finish_reason": response.finish_reason,
        "tool_calls": _tool_call_names(response),
        "cost": tracker.to_usage(),
        "content": _redact_sensitive(response.content),
    }
    if streaming:
        payload["streaming"] = True
    return payload
