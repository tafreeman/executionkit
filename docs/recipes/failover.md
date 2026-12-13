---
tags:
  - recipe
  - reliability
---

# Fail over between providers

This recipe keeps requests going when one provider is rate-limited. The adapter
below tries providers in order and moves to the next one only when the current
provider raises `RateLimitError`.

```python
import asyncio
import os
from collections.abc import Sequence
from typing import Any

from executionkit import (
    LLMProvider,
    LLMResponse,
    Provider,
    RateLimitError,
    consensus,
)


class FailoverProvider:
    """Try each provider until one completes the request."""

    def __init__(self, providers: Sequence[LLMProvider]) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        self._providers = tuple(providers)

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        **kwargs: Any,
    ) -> LLMResponse:
        last_error: RateLimitError | None = None

        for provider in self._providers:
            try:
                return await provider.complete(messages, **kwargs)
            except RateLimitError as error:
                last_error = error

        assert last_error is not None
        raise last_error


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
        provider = FailoverProvider([primary, secondary])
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

`LLMProvider` is a structural protocol, so the adapter does not inherit from any
ExecutionKit class. Its `complete()` method is enough for patterns that do not use
tools or streaming.

## Failure behavior

The adapter catches only `RateLimitError`, so any other error leaves it without
trying the next provider. If every provider is rate-limited, it raises the last
`RateLimitError`. The pattern's `RetryConfig` then retries the whole chain from
the first provider for that error or a `ProviderError`, while authentication
errors and invalid requests (`PermanentError`) reach your code unchanged.

`result.cost` holds the usage returned by whichever provider completed each call.
A failed attempt can still count as an LLM call, but it usually adds no tokens
because the provider sent back no usage.

## Tool calls and streaming

The adapter above implements only `LLMProvider`. Do not set `supports_tools` or add
`stream()` unless it also passes those calls on to the underlying providers. If the
list mixes providers, decide how to handle their differences in tool schemas and
streaming.

For proactive provider selection, use [`Router`](cost-routing.md). For
per-attempt pacing and retry settings, see
[Execution controls](../guides/execution-controls.md).
