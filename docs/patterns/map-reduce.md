---
tags:
  - pattern
  - parallel
---

# Map-Reduce

`map_reduce()` applies one prompt template to several inputs concurrently, then sends
their outputs to one reduce prompt, so you get a single combined answer from inputs
that can be processed independently.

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

Both template placeholders are **required**, and the function raises a `ValueError` at call time if either one is absent.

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

When the `inputs` collection is empty, the function skips the map phase but still runs the reduce step once. It replaces `{mapped_outputs}` with an empty string, so your reduce prompt can handle the zero-item case.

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

- **At least `map_count + 1` LLM calls**, and retries can increase that number.
  Map calls run concurrently up to `max_concurrency`, and the reduce call starts
  only after every map call succeeds, so if any map call fails, the whole
  pattern fails.
- **The reduce prompt grows with N**, because each map output is appended to it.
  For a large number of inputs or verbose map outputs, monitor
  `result.cost.input_tokens`.
- **Budgets:** call slots are reserved before dispatch, and token limits are
  enforced as pre-dispatch checks. See
  [Execution controls](../guides/execution-controls.md#call-and-token-budgets).

## Errors

| Exception | Cause |
|-----------|-------|
| `ValueError` | `max_concurrency < 1`, `max_tokens < 1`, or missing template placeholder. |
| `BudgetExhaustedError` | `max_cost` exceeded during map or reduce phase. Raised as a plain exception even when several map calls trip the budget at once; the `ExceptionGroup` is kept as `__cause__`. |
| `RateLimitError` / `ProviderError` | Bubbled from `Provider.complete` after retry exhaustion. |
| `ExceptionGroup` | Two or more concurrent map calls failed with different errors and none was a `BudgetExhaustedError`. It holds each error. One failure, or several of the same type, is raised as that error itself, with any group as `__cause__`. |

## Source

[`executionkit/patterns/map_reduce.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/map_reduce.py)
