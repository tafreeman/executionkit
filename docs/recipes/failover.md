---
tags:
  - recipe
  - reliability
---

# Fail over between providers

This recipe keeps requests going when a primary provider is rate-limited or
returns a transient server error. `FallbackProvider` tries providers in priority
order and moves to the next provider when the current one raises
`RateLimitError` or `ProviderError`.

```python
import asyncio
import os

from executionkit import FallbackProvider, Provider, consensus


async def main() -> None:
    async with Provider(
        base_url=os.environ["PRIMARY_BASE_URL"],
        api_key=os.environ["PRIMARY_API_KEY"],
        model=os.environ["PRIMARY_MODEL"],
    ) as primary, Provider(
        base_url=os.environ["SECONDARY_BASE_URL"],
        api_key=os.environ["SECONDARY_API_KEY"],
        model=os.environ["SECONDARY_MODEL"],
    ) as secondary:
        provider = FallbackProvider([primary, secondary])
        result = await consensus(
            provider,
            "Classify this request as billing, technical, or other: "
            "'My card was charged twice.'",
            num_samples=3,
        )
        print(result.value)
        print(result.cost)


asyncio.run(main())
```

`FallbackProvider` satisfies `LLMProvider` and `StreamingProvider` structurally,
so you can pass it anywhere a provider is accepted — including `Kit`, `pipe()`,
`Workflow` steps, and all patterns.

## Failure behavior

By default, `FallbackProvider` fails over on `(RateLimitError, ProviderError)`.
You can customize the exception tuple with `failover_on=(...)`. Non-matching
errors — including `PermanentError` (such as HTTP 401/400) and
`asyncio.CancelledError` — propagate immediately without trying later providers.

If every provider fails with a failover error, `FallbackProvider` re-raises the
last error. When used inside a pattern, the pattern's `RetryConfig` then retries
the chain from the first provider according to its retry policy.

`result.cost` holds the usage returned by whichever provider completed each call.
A failed attempt can still count as an LLM call, but it usually adds no tokens
because the provider sent back no usage.

## Tool calls and streaming

`FallbackProvider` reports tool support truthfully: `supports_tools` is `True`
only when every wrapped provider supports tools.

In `stream()`, `FallbackProvider` fails over only when a provider raises a
failover error **before** yielding the first text chunk. Once a provider has
yielded a chunk, any subsequent error propagates directly so output from two
models is never spliced together. Only the provider that completes the stream
appends to `usage_sink`.

## Combining failover with `Router`

If you already use [`Router`](cost-routing.md) for rule-based selection, pass
`failover=True` so `Router.run()` falls back to `fallback` when the matched rule
provider raises a failover error, or call `Router.as_provider()` to use the
router inside `Kit`, `pipe()`, or `Workflow`:

```python
from executionkit import Kit, RouteRule, Router

router = Router(
    rules=[
        RouteRule(
            name="premium",
            provider=primary,
            predicate=lambda prompt, ctx: ctx.get("tier") == "premium",
        ),
    ],
    fallback=secondary,
    failover=True,
)

kit = Kit(router.as_provider(context={"tier": "premium"}))
```

For proactive provider selection, use [`Router`](cost-routing.md). For
per-attempt pacing and retry settings, see
[Execution controls](../guides/execution-controls.md).
