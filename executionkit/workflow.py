"""Dependency-ordered workflow execution."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, TypeAlias

from executionkit.approval import ApprovalGate, ApprovalRequest
from executionkit.cost import CostTracker
from executionkit.engine.parallel import gather_strict, raise_pattern_error
from executionkit.errors import ExecutionKitError, error_cost, with_cost
from executionkit.observability import TraceCallback, TraceEvent, emit_trace
from executionkit.patterns._checkpoint import (
    deserialize_workflow_checkpoint,
    restore_resume_cursor,
    serialize_workflow_checkpoint,
)
from executionkit.types import PatternResult, TokenUsage

WorkflowRun: TypeAlias = Callable[[dict[str, Any]], Awaitable[Any] | Any]
CheckpointFn: TypeAlias = Callable[["WorkflowCheckpoint"], Awaitable[None] | None]


@dataclass(frozen=True, slots=True)
class Step:
    """A named workflow step with optional dependencies."""

    name: str
    run: WorkflowRun
    depends_on: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class WorkflowCheckpoint:
    """Snapshot of workflow state after a completed step batch.

    Captures the step index (number of completed steps), accumulated
    outputs, and token budget consumed so far.  Both ``to_dict`` and
    ``from_dict`` use only plain Python types so the caller can serialise
    with any backend (JSON, pickle, database, etc.) without a dependency
    on this module.
    """

    step_index: int
    """Number of steps that have been completed."""

    outputs: MappingProxyType[str, Any]
    """Accumulated step outputs, keyed by step name."""

    cost: TokenUsage
    """Aggregate token usage consumed up to this checkpoint."""

    def to_dict(self) -> dict[str, Any]:
        """Serialise to a plain-Python dict.

        JSON-serializability depends on the caller ensuring that all step
        outputs stored in this checkpoint are themselves JSON-safe primitives.
        Non-primitive output values (e.g. custom objects, bytes) will cause
        ``json.dumps`` to raise when applied to the returned dict.
        """
        return serialize_workflow_checkpoint(
            step_index=self.step_index,
            outputs=self.outputs,
            cost=self.cost,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorkflowCheckpoint:
        """Restore a :class:`WorkflowCheckpoint` from a plain-Python dict.

        Raises
        ------
        ValueError
            If the dict is missing a required key or contains a value of the
            wrong type.  The message names the exact missing or malformed field
            so that callers can produce actionable diagnostics.
        """
        step_index, outputs, cost = deserialize_workflow_checkpoint(data)
        return cls(step_index=step_index, outputs=outputs, cost=cost)


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    """Outputs and aggregate cost from a workflow run."""

    outputs: MappingProxyType[str, Any]
    cost: TokenUsage = field(default_factory=TokenUsage)


class Workflow:
    """Run named steps once their dependencies are available."""

    def __init__(self, steps: Sequence[Step]) -> None:
        self.steps = tuple(steps)
        self._validate()

    def _validate(self) -> None:
        names = [step.name for step in self.steps]
        if len(names) != len(set(names)):
            raise ValueError("Workflow step names must be unique")
        known = set(names)
        for step in self.steps:
            missing = set(step.depends_on) - known
            if missing:
                raise ValueError(
                    f"Workflow step {step.name!r} has unknown dependencies: "
                    f"{sorted(missing)}"
                )

    async def _run_step(
        self,
        step: Step,
        context: dict[str, Any],
        *,
        trace: TraceCallback | None,
        approval_gate: ApprovalGate | None,
    ) -> Any:
        if approval_gate is not None:
            await approval_gate.require(
                ApprovalRequest.create(
                    "workflow_step",
                    step.name,
                    {"depends_on": step.depends_on, **dict(step.metadata)},
                )
            )
        await emit_trace(
            trace,
            TraceEvent.create("workflow_step_start", {"step": step.name}),
        )
        maybe_output = step.run(dict(context))
        output = (
            await maybe_output if inspect.isawaitable(maybe_output) else maybe_output
        )
        await emit_trace(
            trace,
            TraceEvent.create("workflow_step_end", {"step": step.name}),
        )
        return output

    async def _run_counted_step(
        self,
        step: Step,
        context: dict[str, Any],
        spent: CostTracker,
        *,
        trace: TraceCallback | None,
        approval_gate: ApprovalGate | None,
    ) -> Any:
        """Run *step* and add its usage to *spent*, whether it succeeds or fails."""
        try:
            output = await self._run_step(
                step, context, trace=trace, approval_gate=approval_gate
            )
        except (ExecutionKitError, ExceptionGroup) as exc:
            spent.add_usage(error_cost(exc))
            raise
        if isinstance(output, PatternResult):
            spent.add_usage(output.cost)
        return output

    async def run(
        self,
        initial_context: Mapping[str, Any] | None = None,
        *,
        trace: TraceCallback | None = None,
        approval_gate: ApprovalGate | None = None,
        checkpoint_fn: CheckpointFn | None = None,
        resume_from: WorkflowCheckpoint | None = None,
    ) -> WorkflowResult:
        """Execute the workflow, optionally checkpointing after each batch.

        Parameters
        ----------
        initial_context:
            Key/value pairs added to the step context before execution. Keys
            must not match workflow step names.
        trace:
            Optional async or sync callback receiving
            :class:`~executionkit.observability.TraceEvent` objects.
        approval_gate:
            Optional gate consulted before each step runs.
        checkpoint_fn:
            Called with a :class:`WorkflowCheckpoint` after each batch of
            completed steps.  The caller is responsible for persisting the
            checkpoint; this library imposes no storage requirement.
        resume_from:
            A previously saved :class:`WorkflowCheckpoint`. Steps whose names
            appear in ``resume_from.outputs`` are skipped. Accumulated outputs
            and token usage are restored. When ``None``, execution starts from
            the beginning.

        Raises
        ------
        ValueError
            If a key in ``initial_context`` collides with the name of one of
            this workflow's steps.
        ExecutionKitError
            From a failing step, with ``cost`` covering the completed and failed
            steps. An ``ExceptionGroup`` from mixed failures carries it too.
        """
        self._check_initial_context(initial_context)

        outputs, completed, prior_cost = restore_resume_cursor(
            initial_context,
            resumed_outputs=resume_from.outputs if resume_from is not None else None,
            resumed_cost=resume_from.cost if resume_from is not None else None,
        )

        spent = CostTracker()
        spent.add_usage(prior_cost)
        pending = {step.name: step for step in self.steps if step.name not in completed}
        completed_count = len(self.steps) - len(pending)

        while pending:
            ready = [
                step
                for step in pending.values()
                if all(dep in outputs for dep in step.depends_on)
            ]
            if not ready:
                raise ExecutionKitError(
                    "Workflow dependencies could not be resolved",
                    cost=spent.to_usage(),
                )

            results = await self._run_wave(
                ready, outputs, spent, trace=trace, approval_gate=approval_gate
            )
            for step, output in zip(ready, results, strict=True):
                outputs[step.name] = (
                    output.value if isinstance(output, PatternResult) else output
                )
                pending.pop(step.name)

            completed_count += len(ready)
            await self._emit_checkpoint(checkpoint_fn, completed_count, outputs, spent)

        return WorkflowResult(outputs=MappingProxyType(outputs), cost=spent.to_usage())

    def _check_initial_context(self, initial_context: Mapping[str, Any] | None) -> None:
        """Reject an ``initial_context`` key that collides with a step name."""
        if initial_context is None:
            return
        step_names = {step.name for step in self.steps}
        colliding = sorted(set(initial_context) & step_names)
        if colliding:
            raise ValueError(
                "initial_context key(s) collide with workflow step name(s): "
                f"{colliding}. A colliding key would be silently returned as "
                "that step's output without the step ever running — rename "
                "the initial_context key(s) or the step(s)."
            )

    async def _run_wave(
        self,
        ready: Sequence[Step],
        outputs: dict[str, Any],
        spent: CostTracker,
        *,
        trace: TraceCallback | None,
        approval_gate: ApprovalGate | None,
    ) -> list[Any]:
        """Run one wave of ready steps concurrently and return their outputs.

        A failure is re-raised with the cost of every completed and failed step
        attached; several failures in one wave become the documented error
        (``BudgetExhaustedError`` first) rather than the raw group.
        """
        try:
            try:
                return await gather_strict(
                    [
                        self._run_counted_step(
                            step,
                            outputs,
                            spent,
                            trace=trace,
                            approval_gate=approval_gate,
                        )
                        for step in ready
                    ]
                )
            except ExceptionGroup as eg:
                raise_pattern_error(eg)
                raise
        except (ExecutionKitError, ExceptionGroup) as exc:
            raise with_cost(exc, spent.to_usage()) from exc.__cause__

    @staticmethod
    async def _emit_checkpoint(
        checkpoint_fn: CheckpointFn | None,
        completed_count: int,
        outputs: Mapping[str, Any],
        spent: CostTracker,
    ) -> None:
        """Hand the caller a checkpoint of the state after a finished wave."""
        if checkpoint_fn is None:
            return
        maybe_checkpoint = checkpoint_fn(
            WorkflowCheckpoint(
                step_index=completed_count,
                outputs=MappingProxyType(dict(outputs)),
                cost=spent.to_usage(),
            )
        )
        if inspect.isawaitable(maybe_checkpoint):
            await maybe_checkpoint
