# Execution controls

These controls limit or measure what a pattern does while it runs, covering call
budgets, retries, pacing, cumulative usage, cost estimates, and traces. They do not
measure the quality of an answer, which is what the [evaluation](evaluation.md)
helpers are for.

## Call and token budgets

A budget stops a pattern from dispatching more calls once its recorded usage reaches
a limit you set. Patterns accept it as `max_cost=TokenUsage(...)`, and `pipe()`
accepts the same idea as `max_budget`.

```python
from executionkit import TokenUsage, consensus

result = await consensus(
    provider,
    "Return only 'yes' or 'no': is 17 prime?",
    num_samples=5,
    max_cost=TokenUsage(
        input_tokens=5_000,
        output_tokens=1_000,
        llm_calls=8,
    ),
)
```

Each field of the budget is interpreted according to its value:

| Value | Meaning in a budget |
|---:|---|
| `0` | No limit for this field. |
| Positive integer | Stop dispatching once recorded usage reaches the value. |
| `-1` | Internal `pipe()` marker for a field exhausted by a prior step. Do not set it in application code. |

Call accounting is strict within one asyncio event loop. The package checks and
reserves a call slot without an `await` between those two operations, so
concurrent samples cannot claim the same slot, and every dispatched retry reserves
another one.

Token limits are checked before each call, using the usage reported by completed
responses. The token count of the next response is unknown before dispatch, so a
successful response can take the recorded total past an input-token or
output-token limit. The limit then blocks the next call. If you need a hard
output bound for each response, also set `max_tokens`.

`CostTracker` and the budget sequence are designed for a single asyncio event
loop and are not thread-safe.

## Retries

`RetryConfig` controls how many times a failed provider call is repeated, how long
each wait can be, and which exceptions qualify:

```python
from executionkit import ProviderError, RateLimitError, RetryConfig

retry = RetryConfig(
    max_retries=2,
    base_delay=0.5,
    max_delay=10.0,
    exponential_base=2.0,
    retryable=(RateLimitError, ProviderError),
)

result = await consensus(provider, prompt, retry=retry)
```

The `max_retries` setting counts the additional attempts after the initial call:

| Value | Maximum dispatched attempts |
|---:|---:|
| `0` | 1 |
| `1` | 2 |
| `3` (the default) | 4 |

Retry delays use full jitter, ranging from zero to the capped exponential delay.
After a `RateLimitError`, the wait is at least the server's `retry_after` value,
capped at `max_retry_after` (300 seconds by default, new in 0.5.0).
The default configuration does not retry `PermanentError`, and
`asyncio.CancelledError` propagates immediately.

Transport retries and pattern-level retries serve different purposes, although their
names are similar:

- `RetryConfig` repeats a failed provider call.
- `structured(max_retries=...)` asks the model to repair invalid JSON.
- `refine_loop(max_iterations=...)` asks for revised content.

Each of these three mechanisms can add model calls to your total, so account for all
of them when you set a call budget.

## Rate control

`TokenBucket` limits the rate of calls, and it has two integration points with
different scopes.

### Pace top-level `Kit` methods

```python
from executionkit import Kit, TokenBucket

kit = Kit(
    provider,
    rate_limiter=TokenBucket(rate=2.0, capacity=4.0),
)
```

This configuration acquires one token before each call to a `Kit` pattern
method. A single `kit.consensus()` call therefore acquires one token, even
though the pattern may dispatch several provider calls.

### Pace each provider attempt

```python
bucket = TokenBucket(rate=2.0, capacity=4.0)
retry = RetryConfig(rate_limit_strategy=bucket)

result = await consensus(provider, prompt, retry=retry)
```

This configuration acquires one token before every initial provider attempt and
every retry. When a `RateLimitError` includes `retry_after`, the bucket starts a
cooldown period before the next acquisition.

Do not attach the same bucket at both levels unless you intentionally want both
limits to apply.

### Streaming is paced but never retried

`Kit.stream_consensus()` and `Kit.stream_react_loop()` acquire a token from the
`Kit` rate limiter like any other method. They take no `retry` argument and ignore
`RetryConfig`, including its `rate_limit_strategy`, because a partial stream cannot
be replayed. A stream that fails is not retried, so wrap the call in your own retry
if you need one.

## Cumulative usage

`Kit` accumulates the cost of every call made through its methods:

```python
from executionkit import Kit

kit = Kit(provider)
first = await kit.consensus("Return only the result of 6 * 7.", num_samples=3)
second = await kit.refine("Explain that result.", max_iterations=2)

print(first.cost)
print(second.cost)
print(kit.usage)
```

When an `ExecutionKitError` carries a partial cost, `Kit` records that cost
before re-raising the exception. Calls made directly through `kit.provider` are
not included in the cumulative total.

## Estimate money from token counts

ExecutionKit does not include a model-price table, so supply current per-token rates
from the provider and account tier you use:

```python
import os

from executionkit import estimate_cost

input_rate = float(os.environ["MODEL_INPUT_RATE_PER_TOKEN"])
output_rate = float(os.environ["MODEL_OUTPUT_RATE_PER_TOKEN"])
estimated = estimate_cost(
    result.cost,
    input_rate=input_rate,
    output_rate=output_rate,
)
```

If your provider charges a different rate for prompt caching, pass
`cached_input_rate` and `cache_write_rate`. Without them, cached tokens are priced at
`input_rate`.

The function performs only the arithmetic and does not validate rates, currencies,
discounts, or model names.

## Trace execution

To observe execution as it happens, pass a synchronous or asynchronous callback
with `trace=`:

```python
from executionkit import TraceEvent, consensus


async def handle_trace(event: TraceEvent) -> None:
    print(event.kind, dict(event.payload))


result = await consensus(provider, prompt, trace=handle_trace)
```

Built-in event kinds include:

- `llm_call_start`, `llm_call_end`, and `llm_call_error`;
- `tool_call_start` and `tool_call_end`;
- `workflow_step_start` and `workflow_step_end`; and
- `plan_step_start` and `plan_step_end`.

LLM traces emitted by the package redact credential-shaped text before they
include response content, and tool-start traces include argument keys but redact
their values by default. Treat trace callbacks as a data-export boundary anyway,
because caller-owned callbacks can log or transmit every payload they receive.

When the `otel` extra is installed, `executionkit.observability.llm_span()` and
`record_llm_span_attributes()` can add spans to an OpenTelemetry SDK that your
application has configured. The package does not configure an exporter.

Each span is named `llm.call` and uses the attribute names from the
[OpenTelemetry GenAI conventions v0.1.0](https://github.com/open-telemetry/semantic-conventions-genai/tree/v0.1.0):

| Attribute | Value |
| --- | --- |
| `gen_ai.operation.name` | `chat` |
| `gen_ai.provider.name` | `openai` for `Provider`, `anthropic` for `ClaudeAgentProvider` |
| `gen_ai.request.model`, `gen_ai.response.model` | The model you asked for, and the one that the endpoint says answered |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | Token counts, left out when the endpoint reports none |
| `error.type` | The exception class, when the call fails |

`gen_ai.provider.name` names the API that the call speaks. A local server that is
compatible with OpenAI is therefore also `openai`.

These conventions still have Development status, so a later release may rename an
attribute. The older names `llm.model`, `llm.input_tokens` and `llm.output_tokens`
are deprecated. They stay until at least 0.7.0, so move dashboards to the new names
before then. No prompt or response text goes on a span.

### Summarize the calls

`TraceCollector` is a ready-made callback, new in 0.5.0, that joins the
`llm_call_*` events into one record per logical call. Use it when you want
latency, retry, and token totals for a run without writing your own handler:

```python
from executionkit import MockProvider, TraceCollector, consensus

collector = TraceCollector()
await consensus(MockProvider(responses=["FR"]), "ISO code?", num_samples=3, trace=collector)

summary = collector.summary()
print(summary["calls"], summary["retries"], summary["failed"])
print(summary["usage"]["input_tokens"])
```

Output:

```text
3 0 0
None
```

Token totals cover only the calls whose provider reported usage, so the total here
is `None`, not zero, because `MockProvider` reports none. To add a cost estimate,
pass both `input_rate` and `output_rate` to `summary()`. The per-call records are
in `collector.records`.

## Related

- [Configuration defaults](../api/configuration.md)
- [Execution helper API](../api/execution.md)
- [Streaming cost timing](streaming.md)
