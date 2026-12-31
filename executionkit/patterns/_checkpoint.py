"""Private ADR-008 checkpoint serialization, cursor tracking, and resume helpers."""

from __future__ import annotations

import dataclasses
import inspect
import logging
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from executionkit.types import TokenUsage

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from executionkit.cost import CostTracker
    from executionkit.types import CheckpointCallback

_CHECKPOINT_LOGGER_NAME: str = "executionkit.patterns.base"


async def run_checkpoint(
    callback: CheckpointCallback | None,
    index: int,
    state: dict[str, Any],
    *,
    context: str,
) -> None:
    """Invoke a checkpoint callback, awaiting async results and isolating failures.

    Supports both synchronous (``-> None``) and asynchronous
    (``-> Awaitable[None]``) callbacks.  Any exception raised by the callback is
    logged and swallowed so a failing checkpoint never aborts the loop;
    ``asyncio.CancelledError`` (a ``BaseException``, not an ``Exception``) still
    propagates normally.
    """
    if callback is None:
        return
    try:
        result = callback(index, state)
        if inspect.isawaitable(result):
            await result
    except Exception:
        logging.getLogger(_CHECKPOINT_LOGGER_NAME).warning(
            "%s checkpoint callback raised; continuing", context, exc_info=True
        )


def serialize_cost_snapshot(usage: TokenUsage) -> dict[str, int]:
    """Serialize a :class:`TokenUsage` snapshot into a JSON-safe plain dict."""
    return dataclasses.asdict(usage)


def build_react_checkpoint_state(
    *,
    round_index: int,
    last_response: str,
    tool_calls: Sequence[Any],
    tracker: CostTracker,
    messages: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Build a JSON-serializable in-loop checkpoint snapshot for ``react_loop``."""
    return {
        "round": round_index,
        "last_response": last_response,
        "tool_calls_made": [tc.name for tc in tool_calls],
        "cost": serialize_cost_snapshot(tracker.snapshot()),
        "messages": list(messages),
    }


def build_refine_checkpoint_state(
    *,
    iteration: int,
    current_text: str,
    current_score: float,
    tracker: CostTracker,
) -> dict[str, Any]:
    """Build a JSON-serializable in-loop checkpoint snapshot for ``refine_loop``."""
    return {
        "iteration": iteration,
        "current_text": current_text,
        "current_score": current_score,
        "cost": serialize_cost_snapshot(tracker.snapshot()),
    }


def serialize_workflow_checkpoint(
    *,
    step_index: int,
    outputs: Mapping[str, Any],
    cost: TokenUsage,
) -> dict[str, Any]:
    """Serialize workflow checkpoint fields into a plain-Python dict."""
    return {
        "step_index": step_index,
        "outputs": dict(outputs),
        "cost": {
            "input_tokens": cost.input_tokens,
            "output_tokens": cost.output_tokens,
            "llm_calls": cost.llm_calls,
            "cached_input_tokens": cost.cached_input_tokens,
            "cache_write_tokens": cost.cache_write_tokens,
            "reasoning_tokens": cost.reasoning_tokens,
        },
    }


def deserialize_workflow_checkpoint(
    data: dict[str, Any],
) -> tuple[int, MappingProxyType[str, Any], TokenUsage]:
    """Validate and restore ``(step_index, outputs, cost)`` from a plain dict."""
    required_top: tuple[str, ...] = ("step_index", "outputs", "cost")
    required_cost: tuple[str, ...] = ("input_tokens", "output_tokens", "llm_calls")

    for key in required_top:
        if key not in data:
            raise ValueError(
                f"WorkflowCheckpoint.from_dict: missing required key {key!r}"
            )

    if not isinstance(data["cost"], dict):
        raise ValueError(
            "WorkflowCheckpoint.from_dict: 'cost' must be a dict, "
            f"got {type(data['cost']).__name__!r}"
        )
    cost_data: dict[str, Any] = data["cost"]

    for key in required_cost:
        if key not in cost_data:
            raise ValueError(
                f"WorkflowCheckpoint.from_dict: missing required key 'cost.{key}'"
            )

    if not isinstance(data["outputs"], dict):
        raise ValueError(
            "WorkflowCheckpoint.from_dict: 'outputs' must be a dict, "
            f"got {type(data['outputs']).__name__!r}"
        )

    return (
        int(data["step_index"]),
        MappingProxyType(dict(data["outputs"])),
        TokenUsage(
            input_tokens=int(cost_data["input_tokens"]),
            output_tokens=int(cost_data["output_tokens"]),
            llm_calls=int(cost_data["llm_calls"]),
            cached_input_tokens=int(cost_data.get("cached_input_tokens", 0)),
            cache_write_tokens=int(cost_data.get("cache_write_tokens", 0)),
            reasoning_tokens=int(cost_data.get("reasoning_tokens", 0)),
        ),
    )


def restore_resume_cursor(
    initial_context: Mapping[str, Any] | None,
    *,
    resumed_outputs: Mapping[str, Any] | None,
    resumed_cost: TokenUsage | None,
) -> tuple[dict[str, Any], set[str], TokenUsage]:
    """Initialize ``(outputs, completed_cursor, prior_cost)`` for fresh or resumed runs.

    Tracks completed step names independently of ``outputs`` membership so that
    keys seeded via *initial_context* on a fresh run are never mistaken for
    already-executed steps.
    """
    if resumed_outputs is not None:
        return (
            dict(resumed_outputs),
            set(resumed_outputs),
            resumed_cost if resumed_cost is not None else TokenUsage(),
        )
    return dict(initial_context or {}), set(), TokenUsage()
