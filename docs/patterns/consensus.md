---
tags:
  - pattern
  - voting
---

# Consensus

`consensus()` runs **N independent completions in parallel** with the same prompt at higher temperature, normalizes whitespace, and votes on the result. The winning response is returned with an `agreement_ratio` score so the caller can gate on confidence.

## When to use / when not to use

| Use it when… | Avoid it when… |
|--------------|----------------|
| The answer is a short factual or classification label. | The answer is long-form prose — voting on long strings rarely matches. |
| You can tolerate `N×` cost and want an agreement signal across independent samples. | Latency matters more than reliability. |
| You can run calls in parallel (the provider supports concurrency). | The model is rate-limited tightly enough that `N` parallel calls trigger 429s. |
| Tie-handling is acceptable and you check `tie_count`. | A tie must never be resolved by first occurrence. |

## Call flow

```mermaid
sequenceDiagram
    participant App
    participant consensus
    participant Provider
    App->>consensus: consensus(provider, prompt, num_samples=5)
    consensus->>consensus: spawn 5 coros via gather_strict
    par parallel
        consensus->>Provider: complete(messages, temperature=0.9)
        consensus->>Provider: complete(messages, temperature=0.9)
        consensus->>Provider: complete(messages, temperature=0.9)
        consensus->>Provider: complete(messages, temperature=0.9)
        consensus->>Provider: complete(messages, temperature=0.9)
    end
    consensus->>consensus: normalize whitespace + Counter most_common
    alt strategy = unanimous and not all match
        consensus-->>App: raise ConsensusFailedError
    else
        consensus-->>App: PatternResult(value=winner, score=agreement_ratio, ...)
    end
```

## Minimal example

```python
import asyncio
import os
from executionkit import Provider, consensus

async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await consensus(
            provider,
            "Classify this support ticket as exactly one of "
            "'billing', 'tech', or 'other':\n\n"
            "'My card was charged twice this month.'",
            num_samples=5,
            strategy="majority",                # or "unanimous"
        )

        print(result.value)                          # 'billing'
        print(result.metadata["agreement_ratio"])    # e.g. 0.8 = 4 of 5
        print(result.metadata["unique_responses"])   # 2
        print(result.metadata["tie_count"])          # 1 = no tie
        print(result.cost.llm_calls)                 # 5

asyncio.run(main())
```

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `num_samples` | `5` | Parallel completions to run. Must be `>= 1`. |
| `strategy` | `"majority"` | `"majority"` or `"unanimous"`. Accepts `VotingStrategy` enum or string. |
| `temperature` | `0.9` | Sampling temperature sent to the provider. Its effect depends on the endpoint. |
| `max_tokens` | `4096` | Per-completion token cap. |
| `max_concurrency` | `5` | Semaphore limit for parallel calls. |
| `retry` | `DEFAULT_RETRY` | Per-call retry config for transient errors. |
| `max_cost` | `None` | `TokenUsage` budget shared across all samples. |
| `trace` | `None` | Optional callback for `llm_call_*` events. |

## Metadata keys

| Key | Type | Meaning |
|-----|------|---------|
| `agreement_ratio` | `float` | Fraction of samples matching the winner (`top_count / num_samples`). |
| `unique_responses` | `int` | Number of distinct response strings observed (after whitespace normalization). |
| `tie_count` | `int` | Number of responses tied for the top vote count. For majority voting, `1` is a clean win and values above `1` are ties. Unanimous success reports `0`. |

## Cost characteristics

- **`O(num_samples)` LLM calls.** All calls are issued concurrently up to `max_concurrency`.
- **Concurrent.** Calls run concurrently up to `max_concurrency`; provider
  queuing and rate limits still affect elapsed time.
- **Call-budget enforcement is safe within one asyncio event loop.**
  `checked_complete` reserves the call slot before awaiting, so concurrent
  samples cannot claim the same slot. Retries count as new attempts.
- **Token budgets are pre-dispatch checks.** A completed response can take the
  recorded total past a token limit; the next call is then blocked.

## Errors

| Exception | Cause |
|-----------|-------|
| `ValueError` | `num_samples < 1`. |
| `ConsensusFailedError` | `strategy="unanimous"` and responses differ. |
| `BudgetExhaustedError` | `max_cost` exceeded mid-sample. Raised as a plain exception even when several samples trip the budget at once; the `ExceptionGroup` is kept as `__cause__`. |
| `RateLimitError` / `ProviderError` | Bubbled from `Provider.complete` after retry exhaustion. |
| `ExceptionGroup` | Two or more concurrent samples failed (for example, several hit `max_cost` at once). It holds each error. Exactly one failure is raised on its own, not wrapped. Catch both cases with `except* BudgetExhaustedError:`. |

## Tips

- **Whitespace is normalized for voting** (`re.sub(r"\s+", " ", text.strip())`). Two responses differing only in trailing newlines count as identical. The original (un-normalized) winning string is returned.
- Choose `temperature` for the endpoint and task. More variation can expose
  disagreement, but it can also reduce the chance of a clear winner.
- **Constrain the answer space** in the prompt ("answer with exactly one of: …"). Free-form responses rarely vote cleanly.
- **Gate on `agreement_ratio`** before trusting the answer:

  ```python
  if result.metadata["agreement_ratio"] < 0.6:
      # Fall back to a stronger model or human review
      ...
  ```

## Source

[`executionkit/patterns/consensus.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/consensus.py)
