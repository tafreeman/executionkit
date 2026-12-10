---
tags:
  - pattern
  - parallel
---

# Map-Reduce

`map_reduce()` applies one prompt template to several inputs concurrently, then
sends their outputs to one reduce prompt.

## When to use / when not to use

| Use it when… | Avoid it when… |
|--------------|----------------|
| You need to process N independent items with the same prompt. | Items depend on each other's outputs — use sequential chaining instead. |
| The final answer benefits from combining partial results (summaries, classifications, extractions). | N is very large and token cost per item is high — bound with `max_concurrency` and monitor `cost`. |
| You want to process items concurrently and then combine their results. | The final call does not need the map outputs. |

## Call flow

```mermaid
sequenceDiagram
    participant App
    participant map_reduce
    participant Provider

    App->>map_reduce: map_reduce(provider, inputs, map_template, reduce_template)
    par concurrent map (bounded by max_concurrency)
        map_reduce->>Provider: complete(map_template.format(item=inputs[0]))
        map_reduce->>Provider: complete(map_template.format(item=inputs[1]))
        map_reduce->>Provider: complete(map_template.format(item=inputs[N-1]))
    end
    map_reduce->>map_reduce: join outputs with separator
    map_reduce->>Provider: complete(reduce_template.format(mapped_outputs=joined))
    Provider-->>map_reduce: final answer
    map_reduce-->>App: PatternResult(value=final_answer, ...)
```

## Minimal example

```python
import asyncio
import os
from executionkit import Provider, map_reduce

DOCS = [
    "ExecutionKit ships zero runtime dependencies.",
    "All patterns are async coroutines returning PatternResult.",
    "MockProvider is used in tests to avoid real API calls.",
]

async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await map_reduce(
            provider,
            inputs=DOCS,
            map_prompt_template="Extract one key fact from: {item}",
            reduce_prompt_template=(
                "You have these key facts:\n{mapped_outputs}\n\n"
                "Write a two-sentence summary."
            ),
        )
        print(result.value)
        print(result.metadata["map_count"])    # 3
        print(result.metadata["total_calls"])  # 4  (3 map + 1 reduce)
        print(result.cost.llm_calls)           # 4

asyncio.run(main())
```

## Template placeholders

| Placeholder | Used in | Replaced with |
|-------------|---------|---------------|
| `{item}` | `map_prompt_template` | Each input string in turn |
| `{mapped_outputs}` | `reduce_prompt_template` | All map results joined by `\n\n---\n\n` |

Both placeholders are **required**. A `ValueError` is raised at call time if either is absent.

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `max_concurrency` | `10` | Semaphore limit for parallel map calls. Must be `>= 1`. |
| `temperature` | `0.3` | Sampling temperature for both map and reduce calls. |
| `max_tokens` | `4096` | Per-completion token cap. |
| `max_cost` | `None` | `TokenUsage` budget shared across all calls. |
| `retry` | `DEFAULT_RETRY` | Per-call retry config for transient errors. |
| `trace` | `None` | Optional callback for `llm_call_*` events. |
| `stream` | `False` | `True` is rejected because the reduce call needs complete map outputs. |

## Empty inputs

When `inputs` is empty the map phase is skipped entirely. The reduce step is still called once with `{mapped_outputs}` replaced by an empty string, allowing the reduce prompt to handle the zero-item case gracefully.

```python
result = await map_reduce(
    provider,
    inputs=[],
    map_prompt_template="Summarize: {item}",
    reduce_prompt_template="Items: {mapped_outputs}. No items were provided.",
)
# result.metadata["map_count"] == 0
# result.metadata["total_calls"] == 1
```

## Metadata keys

| Key | Type | Meaning |
|-----|------|---------|
| `map_count` | `int` | Number of items mapped (length of `inputs`). |
| `reduce_calls` | `int` | Always `1` (one reduce completion). |
| `total_calls` | `int` | `map_count + 1` when no attempt was retried; higher if a map or reduce call was retried (retries count as extra wire attempts). |

## Cost characteristics

- **At least `map_count + 1` LLM calls.** Retries can increase the count. Map
  calls run concurrently up to `max_concurrency`; the reduce call starts after
  all map calls succeed.
- **Reduce prompt grows with N.** Each map output is appended to the reduce prompt. For large N or verbose map outputs, monitor `result.cost.input_tokens`.
- **Call-budget reservations are safe within one asyncio event loop.**
  Concurrent map calls cannot claim the same remaining call slot. Token limits
  are pre-dispatch checks and may be crossed by the final successful response.

## Errors

| Exception | Cause |
|-----------|-------|
| `ValueError` | `max_concurrency < 1`, `max_tokens < 1`, or missing template placeholder. |
| `BudgetExhaustedError` | `max_cost` exceeded during map or reduce phase. Raised as a plain exception even when several map calls trip the budget at once; the `ExceptionGroup` is kept as `__cause__`. |
| `RateLimitError` / `ProviderError` | Bubbled from `Provider.complete` after retry exhaustion. |
| `ExceptionGroup` | Two or more concurrent map calls failed (for example, several hit `max_cost` at once). It holds each error. Exactly one failure is raised on its own, not wrapped. Catch both cases with `except* BudgetExhaustedError:`. |

## Source

[`executionkit/patterns/map_reduce.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/map_reduce.py)
