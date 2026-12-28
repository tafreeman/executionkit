# Configuration reference

This page lists the public defaults that affect provider calls, retries, pacing,
budgets, sessions, and workflows, so you can check what happens when you leave an
argument out. For the parameters of one pattern, see the Parameters table on its own
[pattern page](../patterns/index.md).

## Provider

```text
Provider(
    base_url: str,
    model: str,
    api_key: str = "",
    default_temperature: float | None = 0.7,
    default_max_tokens: int | None = 4096,
    timeout: float = 120.0,
    send_temperature: bool = True,
    max_tokens_param: Literal["max_tokens", "max_completion_tokens"] | None = "max_tokens",
)
```

- `base_url` must use `http` or `https`, and the client appends
  `/chat/completions` to it. Use the final URL, because redirects do not work. With
  the `httpx` extra the client does not follow them, and without it, `urllib`
  follows a 301, 302, or 303 as a `GET` that carries no prompt and no authorization
  header.
- An empty `api_key` means the client omits the authorization header.
- `timeout` is the time allowed for each request, in seconds.
- `default_temperature` and `default_max_tokens` apply only when
  `Provider.complete()` or `Provider.stream()` receives `None` for the
  corresponding argument. Setting either default to `None` omits that key when
  the call also passes `None`. Public patterns pass their own defaults, so pass
  `temperature=None` or `max_tokens=None` on the pattern call, or configure
  `send_temperature` and `max_tokens_param` on `Provider`.
- `send_temperature`: when `False`, `Provider` omits `"temperature"` from every
  request payload even if a pattern or caller passes a value. Useful for
  reasoning models such as `gpt-6-luna` and OpenAI's o-series.
- `max_tokens_param`: controls which key carries the token limit in the request
  payload (`"max_tokens"`, `"max_completion_tokens"`, or `None` to omit the
  token limit entirely). When passing `max_completion_tokens` explicitly via
  `**kwargs`, set `max_tokens_param="max_completion_tokens"` or `None` to avoid
  sending both keys.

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
    max_retry_after: float = 300.0,
)
```

`max_retries` counts the retries after the initial attempt, so the default
configuration permits at most four attempts. The backoff delay uses full jitter,
which means a random value between zero and the capped exponential delay.

!!! warning "Behavior change in 0.4.0: check your installed version"
    The paragraph above describes 0.4.0 and later. In **0.3.0 and earlier**,
    `max_retries` was the *total* attempt count, so `RetryConfig(max_retries=3)`
    made at most 3 attempts, not 4.

    **Migrating from 0.3.0:** to keep the same attempt count, decrement
    `max_retries` by one. `max_retries=0` is a single attempt in every version,
    and a negative `max_retries` now raises `ValueError`. If a pattern's `max_cost`
    sets an `llm_calls` ceiling equal to the old attempt count, a persistently
    failing call now ends in `BudgetExhaustedError` (a `PatternError`) instead
    of the provider's own `ProviderError` one attempt earlier, so widen any
    `except ProviderError` that relied on that ceiling. See the
    [0.4.0 changelog entry](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md#040---2026-09-23).

A configured `rate_limit_strategy` acquires one token before every provider
attempt. After a `RateLimitError`, it also applies the `retry_after` value
carried by the error before it permits the next attempt.

`max_retry_after` caps that server-supplied `retry_after` value in seconds, for
both the retry wait and the token bucket, and it must be zero or greater. It is new
in 0.5.0, and earlier versions wait as long as the server asks.

## TokenBucket

`TokenBucket` limits how fast calls are sent, with an allowance for short bursts:

```text
TokenBucket(rate: float, capacity: float)
```

- `rate` is the number of tokens added per second, and it must be greater than
  zero.
- `capacity` is the maximum burst size, and it must be at least one.
- Each call to `acquire()` consumes one token.
- The object is intended for a single asyncio event loop and is not thread-safe.

A bucket on `RetryConfig` controls individual provider attempts, while a bucket on
`Kit(rate_limiter=...)` controls top-level Kit method calls, so the two are separate
limits.

## Call and token budgets

Patterns accept a budget as `max_cost=TokenUsage(...)`, and `pipe()` calls its
shared budget `max_budget`. In either one, a field set to zero means unlimited. Call
slots are reserved before dispatch, so the recorded call count includes retries.
Token totals are also checked before dispatch, which means a successful response can
cross a token limit, and the next call is then blocked. `CostTracker` and the
budget code are not thread-safe. See
[Execution controls](../guides/execution-controls.md#call-and-token-budgets).

## Pattern defaults

Each pattern page has a Parameters table with defaults:
[consensus](../patterns/consensus.md#parameters),
[refine_loop](../patterns/iterative-refinement.md#parameters),
[react_loop](../patterns/react-loop.md#parameters),
[structured](../patterns/structured.md#parameters),
[map_reduce](../patterns/map-reduce.md#parameters), and
[pipe](../patterns/pipe.md#parameters).

For every pattern, `retry=None` selects `DEFAULT_RETRY`, and `max_cost=None`
means that no pattern budget applies. The `structured(max_retries=...)` argument
counts repair calls and is separate from `RetryConfig.max_retries`, which handles
transport and provider failures.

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

The `messages` list is copied at construction, and only `turn()` reads and
updates that conversation history, while the other Kit methods are independent,
single-shot calls.

`stream_consensus()` and `stream_react_loop()` each stream a single model generation,
and they do not vote or run tools. See [Streaming](../guides/streaming.md).

## Workflow and approval defaults

`Workflow` has no process-wide configuration, and it runs all currently ready
steps as one concurrent batch. `Workflow.run()` can receive an
`initial_context`, a checkpoint callback, or a checkpoint to resume.

`ApprovalGate` applies no timeout unless `timeout_seconds` is set, and its
default timeout policy is `"raise"`. The other two policies are `"deny"` and
`"approve"`. Use `"approve"` only when fail-open behavior is an explicit
application requirement, because it lets an unanswered request through.

## Live evaluation environment

`live_provider_from_env()` returns `None` unless `EXECUTIONKIT_LIVE_EVAL=1` is
set in the environment. When it is enabled, the helper reads
`EXECUTIONKIT_BASE_URL`, `EXECUTIONKIT_MODEL`, and optionally
`EXECUTIONKIT_API_KEY`, as described in the
[Evaluation API](evaluation.md#live-provider-helper). Normal `Provider`
construction does not read these environment variables.

For installation extras, see [Installation](../getting-started/installation.md#optional-extras).
