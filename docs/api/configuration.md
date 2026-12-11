# Configuration reference

Public defaults that affect provider calls, retries, pacing, budgets, sessions,
and workflows. Each pattern's parameters and defaults are in the Parameters
table on its own [pattern page](../patterns/index.md).

## Provider

```text
Provider(
    base_url: str,
    model: str,
    api_key: str = "",
    default_temperature: float = 0.7,
    default_max_tokens: int = 4096,
    timeout: float = 120.0,
)
```

- `base_url` must use `http` or `https`. The client appends
  `/chat/completions` and does not follow redirects.
- An empty `api_key` omits the authorization header.
- `timeout` is per request, in seconds.
- `default_temperature` and `default_max_tokens` apply only when
  `Provider.complete()` or `Provider.stream()` receives `None` for that
  argument. Public patterns pass their own defaults, so set `temperature` and
  `max_tokens` on the pattern call.

## RetryConfig

```text
RetryConfig(
    max_retries: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    exponential_base: float = 2.0,
    retryable: tuple[type[Exception], ...] = (
        RateLimitError,
        ProviderError,
    ),
    rate_limit_strategy: TokenBucket | None = None,
)
```

`max_retries` counts retries after the initial attempt. The default permits at
most four attempts. Backoff uses full jitter between zero and the capped
exponential delay.

!!! warning "Behavior change in 0.4.0: check your installed version"
    The paragraph above describes 0.4.0 and later. In **0.3.0 and earlier**,
    `max_retries` was the *total* attempt count, so `RetryConfig(max_retries=3)`
    made at most 3 attempts, not 4.

    **Migrating from 0.3.0:** to keep the same attempt count, decrement
    `max_retries` by one. `max_retries=0` is a single attempt in every version.
    A negative `max_retries` now raises `ValueError`. If a pattern's `max_cost`
    sets an `llm_calls` ceiling equal to the old attempt count, a persistently
    failing call now ends in `BudgetExhaustedError` (a `PatternError`) instead
    of the provider's own `ProviderError` one attempt earlier, so widen any
    `except ProviderError` that relied on that ceiling. See the
    [0.4.0 changelog entry](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md#040---2026-09-23).

`rate_limit_strategy` acquires one token before every provider attempt. After a
`RateLimitError`, it applies the error's `retry_after` value before the next
attempt.

## TokenBucket

```text
TokenBucket(rate: float, capacity: float)
```

- `rate` is the number of tokens added per second and must be greater than zero.
- `capacity` is the maximum burst size and must be at least one.
- Each `acquire()` consumes one token.
- The object is intended for one asyncio event loop and is not thread-safe.

A bucket on `RetryConfig` controls individual provider attempts. A bucket on
`Kit(rate_limiter=...)` controls top-level Kit method calls. They are separate
limits.

## Call and token budgets

Patterns accept `max_cost=TokenUsage(...)`; `pipe()` calls its shared budget
`max_budget`. A zero field means unlimited. Call slots are reserved before
dispatch, so the call count includes retries. Token totals are checked before
dispatch, so a successful response can cross a token limit and the next call is
then blocked. `CostTracker` and the budget code are not thread-safe. See
[Execution controls](../guides/execution-controls.md#call-and-token-budgets).

## Pattern defaults

Each pattern page has a Parameters table with defaults:
[consensus](../patterns/consensus.md#parameters),
[refine_loop](../patterns/iterative-refinement.md#parameters),
[react_loop](../patterns/react-loop.md#parameters),
[structured](../patterns/structured.md#parameters),
[map_reduce](../patterns/map-reduce.md#parameters), and
[pipe](../patterns/pipe.md#parameters).

For every pattern, `retry=None` means `DEFAULT_RETRY` and `max_cost=None`
means no pattern budget. `structured(max_retries=...)` counts repair calls. It is separate from
`RetryConfig.max_retries`, which handles transport and provider failures.

## Session defaults

```text
Kit(
    provider,
    *,
    track_cost: bool = True,
    messages = None,
    rate_limiter: TokenBucket | None = None,
)
```

`messages` is copied at construction. Only `turn()` reads and updates that
conversation history. Other Kit methods are single-shot calls.

`stream_consensus()` and `stream_react_loop()` each stream one model
generation. They do not vote or run tools. See [Streaming](../guides/streaming.md).

## Workflow and approval defaults

`Workflow` has no process-wide settings. It runs all currently ready steps as
one concurrent batch. `Workflow.run()` can receive an `initial_context`, a
checkpoint callback, or a checkpoint to resume.

`ApprovalGate` has no timeout unless `timeout_seconds` is set. Its default
timeout policy is `"raise"`. The other policies are `"deny"` and `"approve"`;
use `"approve"` only when fail-open behavior is an explicit application
requirement.

## Live evaluation environment

`live_provider_from_env()` returns `None` unless `EXECUTIONKIT_LIVE_EVAL=1` is
set. It reads `EXECUTIONKIT_BASE_URL`, `EXECUTIONKIT_MODEL`, and optionally
`EXECUTIONKIT_API_KEY`; see the
[Evaluation API](evaluation.md#live-provider-helper). Normal `Provider`
construction does not read these variables.

For installation extras, see [Installation](../getting-started/installation.md#optional-extras).
