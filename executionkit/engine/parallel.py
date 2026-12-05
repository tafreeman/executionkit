"""Parallel execution utilities with concurrency limiting."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from executionkit._constants import DEFAULT_MAX_CONCURRENCY
from executionkit.errors import BudgetExhaustedError

if TYPE_CHECKING:
    from collections.abc import Coroutine


async def gather_resilient(
    coros: list[Coroutine[Any, Any, Any]],
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> list[Any | BaseException]:
    """Run coroutines concurrently, returning exceptions as values.

    Uses ``asyncio.gather(return_exceptions=True)`` with a semaphore to limit
    concurrency. NOTE: with ``return_exceptions=True`` a *child* coroutine's
    ``CancelledError`` (or any ``BaseException``) is returned as a value in the
    result list, NOT propagated — only cancellation of the gather task itself
    propagates. Callers must inspect the results and re-raise any non-``Exception``
    ``BaseException`` (``CancelledError`` / ``KeyboardInterrupt`` / ``SystemExit``)
    so control-flow signals are never silently swallowed.

    Args:
        coros: List of coroutines to execute.
        max_concurrency: Maximum number of concurrent tasks.

    Returns:
        List of results or exception objects, preserving input order.
    """
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    semaphore = asyncio.Semaphore(max_concurrency)

    async def _run(coro: Coroutine[Any, Any, Any]) -> Any:
        async with semaphore:
            return await coro

    return await asyncio.gather(*[_run(c) for c in coros], return_exceptions=True)


async def gather_strict(
    coros: list[Coroutine[Any, Any, Any]],
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> list[Any]:
    """Run coroutines concurrently with all-or-nothing semantics.

    Uses ``asyncio.TaskGroup`` for structured concurrency. If a single
    exception occurs it is unwrapped from the ``ExceptionGroup``.

    Args:
        coros: List of coroutines to execute.
        max_concurrency: Maximum number of concurrent tasks.

    Returns:
        List of results preserving input order.

    Raises:
        Exception: The single unwrapped exception when exactly one task fails.
        ExceptionGroup: When multiple tasks fail simultaneously.
    """
    if max_concurrency < 1:
        raise ValueError(f"max_concurrency must be >= 1, got {max_concurrency}")
    semaphore = asyncio.Semaphore(max_concurrency)
    results: list[Any] = [None] * len(coros)

    async def _run(index: int, coro: Coroutine[Any, Any, Any]) -> None:
        async with semaphore:
            results[index] = await coro

    try:
        async with asyncio.TaskGroup() as tg:
            for i, coro in enumerate(coros):
                tg.create_task(_run(i, coro))
    except ExceptionGroup as eg:
        if len(eg.exceptions) == 1:
            raise eg.exceptions[0] from eg
        raise

    return results


def raise_if_uniform(group: BaseExceptionGroup[Any]) -> None:
    """Re-raise the first member of *group* if every member has the same type.

    ``gather_strict`` raises an ``ExceptionGroup`` when more than one task
    fails. When those failures are all the same error (typically several
    samples hitting the same ``BudgetExhaustedError``), patterns documented
    to raise that error should raise it, so ``except BudgetExhaustedError``
    works. The original group is kept as ``__cause__``. Returns normally when
    the members differ, so the caller can re-raise the group.
    """
    first = group.exceptions[0]
    if all(type(exc) is type(first) for exc in group.exceptions):
        raise first from group


def raise_pattern_error(group: BaseExceptionGroup[Any]) -> None:
    """Re-raise the error a pattern documents instead of a raw group.

    Used by ``consensus``, ``map_reduce`` and ``Workflow.run`` around
    ``gather_strict``. In order:

    1. If any member is a :exc:`BudgetExhaustedError`, raise the first one.
       Running out of budget is the documented outcome of those calls, and a
       sibling task's unrelated failure in the same instant must not turn it
       into an ``ExceptionGroup`` that ``except BudgetExhaustedError`` misses.
    2. Otherwise defer to :func:`raise_if_uniform`.

    The original group is kept as ``__cause__`` either way, so no failure is
    lost. Returns normally when the members differ and none is a budget
    error, so the caller can re-raise the group.
    """
    for exc in group.exceptions:
        if isinstance(exc, BudgetExhaustedError):
            raise exc from group
    raise_if_uniform(group)
