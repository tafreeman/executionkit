# Execution helper API

## Session

::: executionkit.kit.Kit

`Kit` adds up the usage of successful calls made through its methods, plus any
partial cost an `ExecutionKitError` carries, which can be zero after billed calls
(provider errors, failed consensus). It does not see calls you make directly
through `kit.provider`.

## Retry, pacing, and cost

::: executionkit.engine.retry.RetryConfig

`DEFAULT_RETRY` uses these values.

```python
RetryConfig(
    max_retries=3,
    base_delay=1.0,
    max_delay=60.0,
    exponential_base=2.0,
)
```

`max_retries` counts calls after the initial attempt, so the default allows at most
four dispatched attempts for a retryable failure. Only `RateLimitError` and
`ProviderError` are retried by default. The backoff ceiling doubles with each
attempt up to `max_delay`, and the actual wait is a random value below that ceiling
(full jitter), which spreads out retries from many tasks that failed at the same
time. For a `RateLimitError`, the wait is never shorter than the error's
`retry_after`, even when that exceeds `max_delay`.

::: executionkit.engine.rate_bucket.TokenBucket

::: executionkit.cost.CostTracker

::: executionkit.cost.estimate_cost

::: executionkit.engine.convergence.ConvergenceDetector

`CostTracker` is mutable and safe to share between asyncio tasks on one event loop,
but it is not thread-safe, because its counters are plain integers with no lock.

## Routing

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

The lower-level OpenTelemetry helpers live in `executionkit.observability` and are
not exported from the package root.

::: executionkit.observability.llm_span

::: executionkit.observability.record_llm_span_attributes

## Exceptions

All package exceptions derive from `ExecutionKitError`, and each instance carries
`cost` and `metadata`. `cost` is filled in only where a pattern attaches it, as
`BudgetExhaustedError` and `MaxIterationsError` do. A `ProviderError`,
`RateLimitError` or `ConsensusFailedError` can report zero cost even after billed
calls.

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
