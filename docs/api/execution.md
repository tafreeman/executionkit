# Execution helper API

This page covers the helpers that surround a pattern call, including the session,
retries, pacing, cost, routing, workflows, approval, and tracing, along with the
exception hierarchy.

## Session

::: executionkit.kit.Kit

`Kit` adds up the usage of successful calls made through its methods, plus the
partial cost carried by an `ExecutionKitError` or an `ExceptionGroup`. It does
not see calls you make directly through `kit.provider`.

## Retry, pacing, and cost

::: executionkit.engine.retry.RetryConfig

`DEFAULT_RETRY` uses these values.

```python
RetryConfig(
    max_retries=3,
    base_delay=1.0,
    max_delay=60.0,
    exponential_base=2.0,
    max_retry_after=300.0,
)
```

`max_retries` counts calls after the initial attempt, so the default allows at most
four dispatched attempts for a retryable failure. Only `RateLimitError` and
`ProviderError` are retried by default. The backoff ceiling doubles with each
attempt up to `max_delay`, and the actual wait is a random value below that ceiling
(full jitter), which spreads out retries from many tasks that failed at the same
time. For a `RateLimitError`, the wait is never shorter than the error's
`retry_after`, even when that exceeds `max_delay`. That server-supplied value is
itself capped at `max_retry_after` (300 seconds by default), for the sleep and for
the rate-limit bucket drain, so a bad `Retry-After` header cannot stall a call.

::: executionkit.engine.rate_bucket.TokenBucket

::: executionkit.cost.CostTracker

::: executionkit.cost.estimate_cost

::: executionkit.engine.convergence.ConvergenceDetector

`CostTracker` is mutable and safe to share between asyncio tasks on one event loop,
but it is not thread-safe, because its counters are plain integers with no lock.

## Routing

::: executionkit.routing.FallbackProvider

::: executionkit.routing.RouteRule

::: executionkit.routing.Router

## Workflow

::: executionkit.workflow.Step

::: executionkit.workflow.Workflow

::: executionkit.workflow.WorkflowCheckpoint

::: executionkit.workflow.WorkflowResult

## Planning

::: executionkit.planning.PlanStep

::: executionkit.planning.Plan

::: executionkit.planning.PlanResult

## Approval

::: executionkit.approval.ApprovalRequest

::: executionkit.approval.ApprovalDecision

::: executionkit.approval.ApprovalGate

::: executionkit.approval.ApprovalDeniedError

::: executionkit.approval.ApprovalTimeoutError

## Tracing

::: executionkit.observability.TraceEvent

`TraceCallback` accepts a `TraceEvent` and may return `None` or an awaitable, so a
plain function and an async function both work.

::: executionkit.observability.emit_trace

`TraceCollector` is a ready-made callback that joins the `llm_call_*` events into
one `CallRecord` per logical call. Both are new in 0.5.0. For an example, see
[Execution controls](../guides/execution-controls.md#summarize-the-calls).

::: executionkit.telemetry.TraceCollector

::: executionkit.telemetry.CallRecord

The lower-level OpenTelemetry helpers live in `executionkit.observability` and are
not exported from the package root.

::: executionkit.observability.llm_span

::: executionkit.observability.record_llm_span_attributes

## Exceptions

All package exceptions derive from `ExecutionKitError`, and each instance carries
`cost` and `metadata`. When a pattern raises one, `cost` holds the usage the
pattern had recorded up to that point. `llm_calls` counts every dispatched
attempt, and token counts cover only the responses that came back, so a call that
failed or was cancelled in flight adds no tokens. An error you raise or receive
outside a pattern has zero cost unless you set it.

When concurrent calls in `consensus` or `map_reduce` fail with different error
types, none of them a `BudgetExhaustedError`, you get an `ExceptionGroup`. It has
the same usage in a `cost` attribute, which `Kit` records. Read it with
`getattr(group, "cost")`; the subgroups that `except*` hands you don't keep it.

`pipe`, `Workflow` and `Plan` add the usage of completed steps to the error or
group from a failing step. `Workflow` also counts the other steps that failed in
the same batch, and the usage restored by `resume_from`.

Some failures still lose usage. An exception that is neither an
`ExecutionKitError` nor an `ExceptionGroup` carries no cost, so earlier steps'
usage is lost with it. A `Workflow` step cancelled because a parallel step
failed adds nothing.

```text
ExecutionKitError
├── LLMError
│   ├── RateLimitError
│   ├── PermanentError
│   └── ProviderError
└── PatternError
    ├── BudgetExhaustedError
    ├── ConsensusFailedError
    └── MaxIterationsError
```

`ApprovalDeniedError` and `ApprovalTimeoutError` also derive from
`ExecutionKitError`.

::: executionkit.errors.ExecutionKitError

::: executionkit.errors.LLMError

::: executionkit.errors.RateLimitError

::: executionkit.errors.PermanentError

::: executionkit.errors.ProviderError

::: executionkit.errors.PatternError

::: executionkit.errors.BudgetExhaustedError

::: executionkit.errors.ConsensusFailedError

::: executionkit.errors.MaxIterationsError
