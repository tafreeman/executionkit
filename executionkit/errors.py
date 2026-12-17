"""ExecutionKit exception hierarchy.

The error classes live in this module so callers can import them without
loading the HTTP client. ``executionkit.provider`` re-exports them for
backward compatibility.
"""

from __future__ import annotations

from contextlib import suppress
from types import MemberDescriptorType
from typing import Any, TypeVar

from executionkit.types import TokenUsage

_ErrorT = TypeVar("_ErrorT", bound=BaseException)


class ExecutionKitError(Exception):
    """Base exception for all ExecutionKit errors."""

    def __init__(
        self,
        message: str,
        *,
        cost: TokenUsage | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.cost: TokenUsage = cost if cost is not None else TokenUsage()
        self.metadata: dict[str, Any] = metadata if metadata is not None else {}


def error_cost(exc: BaseException) -> TokenUsage:
    """Return the usage *exc* reports.

    An ``ExceptionGroup`` without a ``cost`` of its own reports the sum of its
    members' costs. Any other exception without one reports zero.
    """
    cost = getattr(exc, "cost", None)
    if isinstance(cost, TokenUsage):
        return cost
    members = exc.exceptions if isinstance(exc, BaseExceptionGroup) else ()
    return sum((error_cost(member) for member in members), TokenUsage())


def set_error_cost(exc: BaseException, cost: TokenUsage) -> None:
    """Set ``cost`` on *exc*, which may be an ``ExceptionGroup`` or slotted."""
    try:
        exc.cost = cost  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        if hasattr(exc, "__dict__"):
            vars(exc)["cost"] = cost


def _copy_slots(source: BaseException, target: BaseException) -> None:
    """Copy ``__slots__`` values, which ``vars()`` does not include."""
    for cls in type(source).__mro__:
        if "__slots__" not in vars(cls):
            continue
        for member in vars(cls).values():
            if isinstance(member, MemberDescriptorType):
                with suppress(AttributeError):  # the slot was never assigned
                    member.__set__(target, member.__get__(source))


def with_cost(exc: _ErrorT, cost: TokenUsage) -> _ErrorT:
    """Return a shallow copy of *exc* that reports *cost*, keeping its traceback.

    ``__init__`` is not called, so a subclass with required arguments survives.
    """
    new_exc = type(exc).__new__(type(exc), *exc.args)
    if hasattr(exc, "__dict__") and hasattr(new_exc, "__dict__"):
        vars(new_exc).update(vars(exc))
    _copy_slots(exc, new_exc)
    set_error_cost(new_exc, cost)
    return new_exc.with_traceback(exc.__traceback__)


class LLMError(ExecutionKitError):
    """Errors originating from LLM provider communication."""


class RateLimitError(LLMError):
    """Provider returned HTTP 429 — retryable after ``retry_after`` seconds."""

    def __init__(
        self,
        message: str,
        *,
        retry_after: float = 1.0,
        cost: TokenUsage | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, cost=cost, metadata=metadata)
        self.retry_after: float = retry_after


class PermanentError(LLMError):
    """Non-retryable provider error (e.g. 401 authentication failure)."""


class ProviderError(LLMError):
    """Catch-all retryable provider error for unexpected HTTP failures."""


class PatternError(ExecutionKitError):
    """Errors raised by reasoning pattern logic."""


class BudgetExhaustedError(PatternError):
    """Token or call budget exceeded."""


class ConsensusFailedError(PatternError):
    """Consensus pattern could not reach agreement."""


class MaxIterationsError(PatternError):
    """Loop pattern exceeded its iteration limit."""
