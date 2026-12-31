---
tags:
  - pattern
  - tools
---

# ReAct Tool Loop

`react_loop()` lets a model request registered tools inside a bounded loop, which is
how a model reaches information or actions that your application controls. Each round
returns either a final answer or one or more tool calls. The loop optionally approves
the calls, then validates and runs them with timeouts, adds their results to the
conversation, and asks the model again.

## When to use / when not to use

| Use it when… | Avoid it when… |
|--------------|----------------|
| The model needs external information (search, API lookup, math, file access). | The model can answer from its own knowledge — single completion is cheaper. |
| Each tool returns a bounded, summarizable result. | Tool outputs are large blobs (PDFs, full HTML pages). Pre-summarize before returning. |
| You can bound the loop (`max_rounds`). | You need long-running stateful agents — use a runtime like [agentic-runtime-platform](https://github.com/tafreeman/agentic-runtime-platform). |
| Your provider supports OpenAI-style tool calling. | Your provider is text-only — tools won't work. |

## Call flow

```mermaid
sequenceDiagram
    participant App
    participant react
    participant Provider
    participant Tool
    App->>react: react_loop(provider, prompt, tools, max_rounds=8)
    loop until final answer or max_rounds
        react->>Provider: complete(messages, tools=schemas)
        Provider-->>react: response (may contain tool_calls)
        alt no tool_calls
            react-->>App: PatternResult(value=content, ...)
        else has tool_calls
            react->>react: append assistant msg with tool_calls
            react->>react: approve (if gated), then validate requested calls
            par accepted tool calls
                react->>Tool: execute(**args) with timeout
                Tool-->>react: result string (truncated to max_observation_chars)
            end
            react->>react: append role="tool" messages
        end
    end
    react-->>App: raise MaxIterationsError
```

## Minimal example

Use the `@tool` decorator (or `Tool.from_function()`) to derive a tool's name,
description, and JSON Schema from Python type annotations and docstrings:

```python
import asyncio
import os
from executionkit import Provider, react_loop, tool


@tool(timeout=2.0)
def get_status(service: str) -> dict[str, str]:
    """Return the current status of a named service.

    Args:
        service: Name of the service to inspect.
    """
    statuses = {
        "billing": "operational",
        "orders": "maintenance",
    }
    return {"service": service, "status": statuses.get(service, "unknown service")}


async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await react_loop(
            provider,
            "Check the billing service and report its status.",
            tools=[get_status],
            max_rounds=4,
        )
        print(result.value)
        print(result.metadata["rounds"])
        print(result.metadata["tool_calls_made"])

asyncio.run(main())
```

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `tools` | `()` | Tools the model may call. |
| `messages` | `None` | Start from this message list instead of `prompt`. Pass exactly one of `prompt` and `messages`. |
| `max_rounds` | `8` | Maximum think-act-observe cycles. Raises `MaxIterationsError` if hit. |
| `max_observation_chars` | `12000` | Truncation limit for each tool result before appending to history. |
| `tool_timeout` | `None` | When set, overrides every tool's own timeout. Otherwise each call uses `Tool.timeout` (default `30.0` s). |
| `max_tool_calls_per_round` | `32` | Maximum requested calls executed in one round. Surplus calls receive rejection observations. |
| `temperature` | `0.3` | Sampling temperature sent to the provider. |
| `max_tokens` | `4096` | Per-completion token cap. |
| `max_cost` | `None` | `TokenUsage` budget across all rounds. |
| `retry` | `DEFAULT_RETRY` | Per-call retry config. |
| `max_history_messages` | `None` | Cap message history length per round. Always preserves the original prompt. |
| `trace` | `None` | Optional callback for `llm_call_*` and `tool_call_*` events. |
| `approval_gate` | `None` | Optional `ApprovalGate` checked before each tool body is executed. Denied calls become tool observations so the model can recover. |
| `redact_trace_args` | `True` | Replace tool argument values in start events with `"[redacted]"`. |
| `on_checkpoint` | `None` | Sync or async callback after each tool-using round. |
| `summarizer` | `None` | Optional async summary callback for history removed from the active window. Without it, trimmed messages are dropped. |
| `schema`, `schema_name`, `strict`, `response_format`, `validator` | Same as [`structured()`](structured.md#parameters) | Check the final answer and return it as a typed value. See [Typed final answers](#typed-final-answers). |
| `max_output_retries` | `3` | Repair requests sent when the final answer fails its check. `0` raises on the first failure. |

## Typed final answers

Pass `schema=` when your code needs a value it can use rather than text:

```python
result = await react_loop(provider, prompt, tools, schema=Answer)
result.value  # an Answer instance
```

If the final answer isn't valid JSON, or fails the schema or the `validator`, the loop
sends the error back to the model and asks again. Each repair counts as a round against
`max_rounds`, and its tokens count against `max_cost`.

Some endpoints refuse `response_format` in a request that also has `tools`. For those,
pass `response_format=False` and describe the format in your prompt, because the model
no longer receives the schema.

`Kit.react()` and `Kit.turn()` take the same arguments.

## Tool definition

You can define tools either by decorating a typed Python function with `@tool` /
`Tool.from_function()` or by constructing `Tool(...)` manually.

### Using `@tool` and `Tool.from_function()`

`@tool` (bare or parameterized as `@tool(name=..., description=..., timeout=...)`)
and `Tool.from_function()` inspect the function signature, type annotations, and
docstring using only the Python standard library:

- **Sync and async callables**: synchronous functions run off the event loop via
  `asyncio.to_thread()`; async functions are awaited directly.
- **Return coercion**: `str` values are returned unchanged; JSON-compatible values
  (`dict`, `list`, `int`, `float`, `bool`, `None`, and dataclasses via
  `dataclasses.asdict()`) are serialized with `json.dumps()`; other objects fall
  back to `str(value)`.
- **Parameter descriptions**: extracted from Google-style (`Args:`) or NumPy-style
  (`Parameters`) docstring sections, or from `Annotated[T, "description"]` metadata.
- **Supported types**: `str`, `int`, `float`, `bool`, `None`, `T | None`
  (`Optional`), `list[T]`, `dict[str, T]`, `Literal`, `Enum`, `Annotated`,
  `TypedDict`, and `dataclass`.
- **Argument conversion**: the model sends JSON, so the wrapper converts it to the
  declared types before your function runs. An `Enum` parameter receives a member
  and a `dataclass` parameter receives an instance. A value that does not fit
  raises an error and your function is not called.

```python
from executionkit import Tool, tool


@tool
def get_weather(city: str, units: str = "celsius") -> dict[str, str]:
    """Return mock weather for a city.

    Args:
        city: City name, such as "London".
        units: Temperature units ("celsius" or "fahrenheit").
    """
    return {"city": city, "units": units, "temp": "18"}


async def fetch_status(service: str) -> str:
    """Check service health."""
    return f"{service}: ok"


status_tool = Tool.from_function(fetch_status, name="check_status", timeout=2.0)
```

### Manual `Tool(...)` construction

For full control over the raw JSON Schema dictionary and async execution callable,
construct `Tool` directly:

```python
@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, Any]                # JSON Schema for arguments
    execute: Callable[..., Awaitable[str]]       # async function returning a string
    timeout: float = 30.0
```

When constructing `Tool(...)` directly, `execute` must be **async** and return a
**string**, so convert non-string results yourself.

### Argument validation and `executionkit[jsonschema]`

The loop validates the arguments before it calls `execute`. The base
installation (Tier A) checks top-level required fields,
`additionalProperties: false`, and primitive types. If a schema — including one
generated by `@tool` or `Tool.from_function()` for `Literal`/`Enum` (`enum`),
`list[T]` (`items`), `T | None` / `Union` (`anyOf`), or nested
`TypedDict`/`dataclass` (`properties`) — uses constraints outside that subset,
the loop **fails closed** and rejects the call unless the `jsonschema` extra
(Tier B) is installed:

```bash
python -m pip install "executionkit[jsonschema]"
```

Even full JSON Schema validation verifies only the structure of the data, not
application authorization. Each tool must still validate paths, identifiers,
permissions, SQL inputs, shell inputs, and other domain rules before it acts.

## Approval gates

Pass an `ApprovalGate` so that a human reviewer, policy service, or test double approves each tool call before side effects happen:

```python
from executionkit import ApprovalDecision, ApprovalGate, react_loop

gate = ApprovalGate(
    lambda request: ApprovalDecision(
        approved=request.subject == "read_only_search",
        reason="writes require review",
    )
)

result = await react_loop(provider, prompt, tools, approval_gate=gate)
```

The gate receives an `ApprovalRequest` whose `subject` is the tool name and whose `metadata["arguments"]` contains the parsed tool arguments, together with `metadata["tool_call_id"]` for correlation. When the gate denies a request, the loop does not call the tool. Instead, it appends a bounded observation such as `Tool 'name' blocked by approval: reason` and allows the model to continue.

## Metadata keys

| Key | Type | Meaning |
|-----|------|---------|
| `rounds` | `int` | Think-act-observe cycles completed. |
| `tool_calls_made` | `int` | Total individual tool invocations across all rounds. |
| `rejected_tool_calls` | `int` | Requested calls not executed because the round exceeded `max_tool_calls_per_round`. |
| `truncated_responses` | `int` | LLM responses cut off due to `finish_reason=length`. |
| `truncated_observations` | `int` | Tool results truncated due to `max_observation_chars`. |
| `messages_trimmed` | `int` | Rounds where history was trimmed by `max_history_messages`. |
| `summarized` | `int` | Rounds where a caller-supplied summary was inserted into the active window. |
| `messages` | `tuple[dict, ...]` | Full stored transcript after the run. |
| `termination_reason` | `TerminationReason` | `NATURAL` on a returned answer; `MAX_ITERATIONS` on the raised limit error. |
| `output_repair_attempts` | `int` | Repair requests sent for the final answer. |
| `schema_name` | `str \| None` | Name of the schema, or `None` without one. |
| `response_format_sent` | `bool` | Whether requests carried a `response_format`. |
| `validated` | `bool` | `True` when a schema or validator accepted the final answer. |

## Cost characteristics

- **`O(rounds)` LLM calls**, bounded by `max_rounds`. Each round is one
  completion, however many tools it calls.
- **Rounds are sequential**, while tool calls inside one round run concurrently, up
  to `max_tool_calls_per_round`.
- **Context grows every round** unless `max_history_messages` is configured. A
  `summarizer` can add a summary of the removed messages to the active request.
- **Tool failures do not crash the loop.** Unknown tools, schema violations,
  timeouts, and exceptions return an error string as the observation, and the
  model can recover.

## Errors

| Exception | Cause |
|-----------|-------|
| `TypeError` | Provider does not satisfy `ToolCallingProvider` (missing `supports_tools=True`). |
| `ValueError` | Invalid limits, both/neither of `prompt` and `messages`, or duplicate tool names. |
| `MaxIterationsError` | `max_rounds` exhausted without a final answer. Includes `cost` and `metadata`. |
| `PatternError` | The final answer still failed its check after `max_output_retries` repairs. Includes `cost` and `metadata`. |
| `BudgetExhaustedError` | `max_cost` exceeded mid-loop. |

## Security notes

- Never pass model-generated text to `eval()`, `exec()`, or a shell, and treat
  every tool argument as untrusted input.
- A tool exception returns only its class name to the model (for example,
  `"Tool 'X' failed: TimeoutError"`), not the exception message or traceback.
- Set short timeouts for network tools, because the default is 30 seconds per call.

See the [security policy](../security.md#tool-execution) for what the loop
checks and what the caller must still do.

## Source

[`executionkit/patterns/react_loop.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/react_loop.py)
