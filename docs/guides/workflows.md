# Workflows and approvals

ExecutionKit has three small helpers for coordinating calls. `Router` picks a
provider before a pattern call, `Workflow` runs named steps once their dependencies
are complete, and `Plan` runs named steps in a fixed order. All three run in the
current process, so there is no database, queue, scheduler, worker pool or
distributed lock behind them, and work stops if the process stops.

## Route a call

```python
from executionkit import RouteRule, Router, consensus

router = Router(
    rules=[
        RouteRule(
            name="review",
            provider=review_provider,
            predicate=lambda prompt, context: context.get("mode") == "review",
        ),
    ],
    fallback=default_provider,
)

result = await router.run(
    consensus,
    "Return only 'pass' or 'fail' for this check.",
    context={"mode": "review"},
    num_samples=3,
)
```

Only the predicates see `context`, and every other keyword argument goes to the
pattern. Rules are checked in order, the first predicate that returns true picks the
provider, and the fallback provider handles everything else. Predicates are your own
code and run before every call, so keep them fast and free of side effects.

## Run dependency-ordered steps

```python
from executionkit import Step, Workflow


async def load(context: dict[str, object]) -> list[str]:
    return ["alpha", "beta"]


async def summarize(context: dict[str, object]) -> str:
    items = context["load"]
    assert isinstance(items, list)
    return ", ".join(str(item) for item in items)


workflow = Workflow(
    [
        Step(name="load", run=load),
        Step(name="summarize", run=summarize, depends_on=("load",)),
    ]
)

result = await workflow.run({"request_id": "r-123"})
print(result.outputs["summarize"])
print(result.cost)
```

Each step receives a copy of the outputs available when its batch starts, and steps
that become ready in the same batch run concurrently. A step may return a plain value
or a `PatternResult`, and the workflow's `cost` adds up only the `PatternResult.cost`
values that steps return, so a step that calls a provider directly is not counted.

Step names must be unique and dependencies must name existing steps, or the
`Workflow` constructor raises `ValueError`. A key in `initial_context` cannot match a
step name either, and `run()` raises `ValueError` when one does.

### Save and resume

To survive a restart, pass a `checkpoint_fn`, which `Workflow` calls after each
completed batch.

```python
import json
from pathlib import Path

from executionkit import WorkflowCheckpoint

checkpoint_path = Path("workflow-checkpoint.json")


def save(checkpoint: WorkflowCheckpoint) -> None:
    checkpoint_path.write_text(
        json.dumps(checkpoint.to_dict()),
        encoding="utf-8",
    )


result = await workflow.run(checkpoint_fn=save)
```

To resume, load the saved checkpoint and pass it as `resume_from`.

```python
saved = json.loads(checkpoint_path.read_text(encoding="utf-8"))
checkpoint = WorkflowCheckpoint.from_dict(saved)
result = await workflow.run(resume_from=checkpoint, checkpoint_fn=save)
```

ExecutionKit does not write files itself; only your callback does. In an
application, write the file atomically and protect it with the same access controls
as the workflow data, because it holds every step output.

On resume, any step whose name appears in `checkpoint.outputs` counts as completed
and is skipped. `step_index` records progress but does not decide which steps to
skip. If you store the checkpoint as JSON, every step output has to be
JSON-compatible.

An exception from `checkpoint_fn` propagates and stops the workflow after that batch
has already run, so make the callback idempotent if your application may retry it.

## Run an ordered plan

```python
from executionkit import Plan, PlanStep


def collect(context: dict[str, object]) -> list[str]:
    return ["one", "two"]


async def write(context: dict[str, object]) -> str:
    items = context["collect"]
    assert isinstance(items, list)
    return ", ".join(str(item) for item in items)


plan = Plan(
    [
        PlanStep("collect", "Collect source values", collect),
        PlanStep("write", "Join the source values", write),
    ]
)

result = await plan.execute()
```

Plan steps run one at a time in declaration order. The `instruction` field is a
description that approval callbacks receive, and `Plan` neither interprets it nor
sends it to a model, so it is context for the approver, not a prompt.

## Require approval

```python
from executionkit import ApprovalDecision, ApprovalGate


def decide(request) -> ApprovalDecision:
    approved = request.subject in {"load", "summarize"}
    return ApprovalDecision(approved=approved, reason="policy result")


gate = ApprovalGate(
    decide,
    timeout_seconds=30.0,
    on_timeout="deny",
)

result = await workflow.run(approval_gate=gate)
```

The callback may be sync or async, and a sync callback runs in a worker thread so the
timeout still applies even when it blocks, for example on `input()`. The `on_timeout`
policy decides what happens when the timeout expires.

| Policy | Result |
|---|---|
| `raise` | Raise `ApprovalTimeoutError`. This is the default. |
| `deny` | Return a denied decision. A required gate then raises `ApprovalDeniedError`. |
| `approve` | Approve after a timeout. This is fail-open and emits a warning. |

`Workflow` and `Plan` call `ApprovalGate.require()`, so a denial stops execution.
`react_loop()` calls `request()` instead and turns a denial into a tool observation,
so the model can choose another action.

An approval gate is not authorization. Your application still has to authenticate
the user and enforce permissions inside the protected operation.

## Choose the right level

| Need | Use |
|---|---|
| Select one provider from request context | `Router` |
| Run a small dependency graph once | `Workflow` |
| Run a fixed sequence once | `Plan` |
| Persist across process restarts | `Workflow` plus caller-owned checkpoint storage |
| Schedule work across machines | A workflow runtime outside ExecutionKit |
| Coordinate several autonomous agents | A higher-level agent runtime |

## Related

- [Execution helper API](../api/execution.md)
- [Architecture](../architecture.md)
- [Security](../security.md)
