---
tags:
  - recipe
  - composition
---

# Compose pattern calls

`pipe()` executes an unconditional sequence of pattern calls, converting the
`value` produced by each step to a string and passing it to the following step.

The following example first extracts facts in JSON format and then generates a
short summary from those extracted facts:

```python
import asyncio
import os
from typing import Any

from executionkit import (
    LLMProvider,
    PatternResult,
    Provider,
    TokenUsage,
    pipe,
    refine_loop,
    structured,
)


def validate_facts(value: Any) -> str | None:
    if not isinstance(value, dict):
        return "Expected a JSON object."
    if not isinstance(value.get("facts"), list):
        return "The 'facts' field must be an array."
    return None


async def extract_facts(
    provider: LLMProvider,
    prompt: str,
    *,
    max_cost: TokenUsage | None = None,
) -> PatternResult[Any]:
    return await structured(
        provider,
        "Extract only supported facts from this text. "
        f"Return {{\"facts\": [string, ...]}}.\n\n{prompt}",
        validator=validate_facts,
        max_retries=2,
        max_cost=max_cost,
    )


async def write_summary(
    provider: LLMProvider,
    prompt: str,
    *,
    max_cost: TokenUsage | None = None,
) -> PatternResult[str]:
    return await refine_loop(
        provider,
        "Write one concise paragraph using only the facts in this JSON. "
        f"Do not add facts.\n\n{prompt}",
        max_iterations=2,
        target_score=0.85,
        max_cost=max_cost,
    )


async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await pipe(
            provider,
            "The deployment began at 09:00 UTC. It completed at 09:12 UTC. "
            "No rollback was required.",
            extract_facts,
            write_summary,
            max_budget=TokenUsage(llm_calls=6),
        )
        print(result.value)
        print(result.cost)
        print(result.metadata["step_costs"])


asyncio.run(main())
```

## What `pipe()` guarantees

- Steps execute in the supplied order with the same provider.
- Shared keyword arguments are filtered according to each step's signature.
- `max_budget` becomes each step's remaining `max_cost`, and the final cost is
  the sum of all step costs.
- An `ExecutionKitError` carries cumulative cost and the completed
  `step_costs`.

The metadata keys and budget arithmetic are documented on the
[Pipe](../patterns/pipe.md) page.

## When not to use a pipe

Write an ordinary asynchronous function instead when a step can be skipped,
repeated, routed to a different provider, or compensated after a failure. Use
`Workflow` when named steps have explicit dependencies and independent steps
that are ready should execute concurrently.

For dependency-based execution, see
[Workflows and approvals](../guides/workflows.md).
