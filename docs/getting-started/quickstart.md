# Quick start

This page takes you from installation to a working three-sample consensus call, and
then shows you the other patterns, cumulative usage tracking, and the synchronous
wrappers.

## 1. Install

```bash
python -m pip install executionkit
```

Once the installation finishes, set your credentials and a model name as environment
variables, which keeps the key out of your source code. For an OpenAI endpoint, the
configuration looks like this:

=== "macOS or Linux"

    ```bash
    export OPENAI_API_KEY="<your-key>"
    export OPENAI_MODEL="<your-model>"
    ```

=== "PowerShell"

    ```powershell
    $env:OPENAI_API_KEY = "<your-key>"
    $env:OPENAI_MODEL = "<your-model>"
    ```

## 2. Run a pattern

Save the following code as `quickstart.py`. It sends the same prompt to the
endpoint three times and votes on the answers:

```python
import asyncio
import os

from executionkit import Provider, consensus


async def main() -> None:
    async with Provider(
        base_url="https://api.openai.com/v1",
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.environ["OPENAI_MODEL"],
    ) as provider:
        result = await consensus(
            provider,
            "Return only the ISO country code for France.",
            num_samples=3,
        )

        print(result.value)
        print(result.score)
        print(result.cost)
        print(dict(result.metadata))


asyncio.run(main())
```

Run it:

```bash
python quickstart.py
```

Your token counts depend on the endpoint, but when all three answers agree, the
output has the following shape:

```text
FR
1.0
TokenUsage(input_tokens=..., output_tokens=..., llm_calls=3)
{'agreement_ratio': 1.0, 'unique_responses': 1, 'tie_count': 1}
```

The `llm_calls` field counts the attempts that were sent, so a retry increases
the count.

If you installed the `httpx` extra, leaving the `async with` block closes the
connection pool. The standard-library transport has no persistent client, but
you can keep the same form so your code stays portable.

## 3. Use a local endpoint

If you run a local Ollama server, the only part you need to change is how the
provider is built:

```python
provider = Provider(
    base_url="http://localhost:11434/v1",
    model="<installed-ollama-model>",
)
```

A default local Ollama install does not need an API key. For other endpoints and
their limits, see [Provider setup](providers.md).

## 4. Choose another pattern

Each example reuses the `provider` you built above.

### Iterative refinement

`refine_loop()` scores an answer and revises it until the score reaches your target
or the loop runs out of iterations:

```python
from executionkit import refine_loop

result = await refine_loop(
    provider,
    "Explain gradient descent to a new software engineer.",
    target_score=0.85,
    max_iterations=3,
)
```

The default evaluator makes one more model call for each answer that is
generated. If you need a predictable scoring rule, pass in your own evaluator
instead.

### Tool loop

`react_loop()` lets the model call functions that you register, which gives it
information it doesn't have on its own:

```python
from executionkit import Tool, react_loop


async def get_status(service: str) -> str:
    return f"{service}: operational"


status_tool = Tool(
    name="get_status",
    description="Return the status of a named service.",
    parameters={
        "type": "object",
        "properties": {"service": {"type": "string"}},
        "required": ["service"],
        "additionalProperties": False,
    },
    execute=get_status,
    timeout=5.0,
)

result = await react_loop(
    provider,
    "Check the status of the billing service.",
    tools=[status_tool],
)
```

Only register tools that you trust. `react_loop()` validates and limits the call
from the model to the tool, but the tool body runs with the permissions of the
current process.

### Structured output

`structured()` parses the model's JSON and runs your validator, and when either step
fails, it sends the error back to the model and asks for a corrected answer:

```python
from executionkit import structured


def validate(value: object) -> str | None:
    if not isinstance(value, dict):
        return "Expected a JSON object."
    if not isinstance(value.get("priority"), int):
        return "'priority' must be an integer."
    return None


result = await structured(
    provider,
    "Return JSON with an integer 'priority' for this ticket: payment failed.",
    validator=validate,
)
```

## 5. Track several calls

When you make several calls, `Kit` keeps a running total of their usage, and it
can also hold a conversation transcript:

```python
from executionkit import Kit

kit = Kit(provider)
await kit.consensus("Return only 'yes' or 'no': is 7 prime?", num_samples=3)
await kit.refine("Explain why 7 is prime.", max_iterations=2)
print(kit.usage)
```

## 6. Call from synchronous code

```python
from executionkit import consensus_sync

result = consensus_sync(provider, "Return only the result of 2 + 2.")
print(result.value)
```

Sync wrappers call `asyncio.run()`, so they raise `RuntimeError` inside an already
running event loop, including async web handlers and most notebook kernels. Use
`await` in those environments.

## Next

- [Patterns overview](../patterns/index.md)
- [Execution controls](../guides/execution-controls.md)
- [API index](../api/index.md)
