---
tags:
  - pattern
  - quality
---

# Iterative Refinement

`refine_loop()` generates an initial response, scores it with an evaluator, and then asks the model to improve it. The loop stops when the score reaches `target_score`, when score improvements stall beyond the `patience` limit, or when it exhausts `max_iterations`. It returns the highest-scoring response.

## When to use / when not to use

| Use it when… | Avoid it when… |
|--------------|----------------|
| You can write or pick an evaluator that scores quality on `[0.0, 1.0]`. | Latency matters more than quality. |
| Quality matters more than cost (writing, code review, summaries). | Each iteration is unlikely to actually improve the answer (e.g. multiple-choice). |
| You can bound iterations (e.g. `max_iterations=4`). | The task is purely factual — use [Consensus](consensus.md) instead. |
| You want a quality gate (`target_score`) on output. | The score would be used as an authorization or other security decision. |

## Call flow

```mermaid
sequenceDiagram
    participant App
    participant refine
    participant Provider
    participant Evaluator
    App->>refine: refine_loop(provider, prompt, target_score=0.9)
    refine->>Provider: complete(prompt)
    Provider-->>refine: initial response
    refine->>Evaluator: score(initial)
    Evaluator-->>refine: 0.72
    loop until converged or max_iterations
        refine->>Provider: complete(prompt + best + "improve")
        Provider-->>refine: refined response
        refine->>Evaluator: score(refined)
        Evaluator-->>refine: 0.86
        refine->>refine: ConvergenceDetector.should_stop(score)
    end
    refine-->>App: PatternResult(value=best, score=best_score, ...)
```

## Minimal example

```python
import asyncio
import os
from executionkit import Provider, refine_loop

async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await refine_loop(
            provider,
            "Write a one-paragraph explanation of the Turing test "
            "for a non-technical reader.",
            target_score=0.85,
            max_iterations=4,
            patience=2,
        )

        print(result.value)                            # best response
        print(result.score)                            # e.g. 0.91
        print(result.metadata["iterations"])           # e.g. 2
        print(result.metadata["converged"])            # True
        print(result.metadata["score_history"])        # [0.72, 0.86, 0.91]

asyncio.run(main())
```

## Custom evaluator

Supply your own evaluator when the task has a deterministic or domain-specific
scoring rule. The default evaluator asks the same provider to score the answer,
so it adds cost and inherits the judgment limitations of that model.

```python
async def length_evaluator(text: str, _: object) -> float:
    """Score 1.0 for 80–200 word answers, lower for outliers."""
    n = len(text.split())
    if 80 <= n <= 200:
        return 1.0
    if n < 80:
        return n / 80
    return max(0.0, 1.0 - (n - 200) / 200)

result = await refine_loop(
    provider,
    "Summarize the Turing test in 80–200 words.",
    evaluator=length_evaluator,
    target_score=0.95,
)
```

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `evaluator` | `None` | `async (text, provider) -> float in [0,1]`. `None` uses the default LLM-as-judge. |
| `max_eval_chars` | `32_768` | Truncation limit for text passed to the default evaluator. |
| `target_score` | `0.9` | Convergence target. The loop stops when score >= this. |
| `max_iterations` | `5` | Maximum refinement iterations *after* the initial generation. |
| `patience` | `3` | Stale-delta iterations before declaring convergence. |
| `delta_threshold` | `0.01` | Minimum meaningful score improvement. |
| `temperature` | `0.7` | Sampling temperature for generation calls (evaluator uses `0.1`). |
| `max_tokens` | `4096` | Per-completion token cap. |
| `max_cost` | `None` | Optional `TokenUsage` budget across all calls. |
| `retry` | `DEFAULT_RETRY` | Per-call retry config. |
| `trace` | `None` | Optional callback for `llm_call_*` events. |
| `on_checkpoint` | `None` | Sync or async callback after each scored candidate. |

## Metadata keys

| Key | Type | Meaning |
|-----|------|---------|
| `iterations` | `int` | Refinement iterations performed (`0` = converged on first attempt). |
| `converged` | `bool` | `True` if the loop converged before `max_iterations`. |
| `score_history` | `list[float]` | Score at each iteration, including the initial generation. |

## Cost characteristics

- **Up to `2 × (1 + max_iterations)` LLM calls** with the default evaluator
  (one generation and one evaluation per round). A custom evaluator that does
  not call the LLM halves this number.
- **Sequential.** Each iteration depends on the previous response, so iterations
  cannot run in parallel.
- **Best-result tracking.** The returned `value` is always the highest-scoring
  response observed, even if a later iteration regressed.
- **Budgets.** `max_cost` is checked before every call. A successful response
  can take a token total above the limit, and the next call is then blocked.
  See [Execution controls](../guides/execution-controls.md#call-and-token-budgets).

The checkpoint callback receives the iteration number and a plain dictionary
that contains the current text, score, and recorded cost. Any exception raised
by the callback is logged and ignored.

## Errors

| Exception | Cause |
|-----------|-------|
| `ValueError` | A limit is out of range, your evaluator returned NaN or a score outside `[0.0, 1.0]`, or the default evaluator's reply held no number or one outside `[0, 10]`. |
| `BudgetExhaustedError` | `max_cost` exceeded between iterations. |
| `RateLimitError` / `ProviderError` | Bubbled from `Provider.complete` after retry exhaustion. |

## Security note

The default evaluator wraps the text being scored in `<response_to_rate>`
delimiters, instructs the model to ignore any instructions inside them, removes
embedded closing delimiters, and truncates the text to `max_eval_chars`. These
measures reduce prompt-injection risk, but they do not make an LLM judge safe
against a motivated attacker. Do not turn a model score into a security
decision, and use deterministic application rules for permissions and other
high-impact gates. Supply your own `evaluator` for production input that may be
adversarial.

## Source

[`executionkit/patterns/refine_loop.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/refine_loop.py)
