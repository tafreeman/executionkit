---
tags:
  - pattern
  - tools
---

# ReAct Tool Loop

`react_loop()` allows a model to request registered tools within a bounded
execution loop. In each round, the model returns either a final answer or one or
more tool calls. The loop validates and optionally approves those calls,
executes them with timeouts, appends their results to the conversation, and then
queries the model again.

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
            react->>react: validate and approve requested calls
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

```python
import asyncio
import os
from executionkit import Provider, Tool, react_loop


async def get_status(service: str) -> str:
    statuses = {
        "billing": "operational",
        "orders": "maintenance",
    }
    return statuses.get(service, "unknown service")

status_tool = Tool(
    name="get_status",
    description="Return the current status of a named service.",
    parameters={
        "type": "object",
        "properties": {"service": {"type": "string"}},
        "required": ["service"],
        "additionalProperties": False,
    },
    execute=get_status,
    timeout=2.0,
)

async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await react_loop(
            provider,
            "Check the billing service and report its status.",
            tools=[status_tool],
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

## Tool definition

```python
@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, Any]                # JSON Schema for arguments
    execute: Callable[..., Awaitable[str]]       # async function returning a string
    timeout: float = 30.0
```

The loop validates the arguments before it calls `execute`. The base
installation checks top-level required fields, `additionalProperties: false`,
and primitive types. If a schema uses constraints outside that subset, such as
nested properties, array items, `enum`, ranges, or patterns, the loop rejects the
call unless the `jsonschema` extra is installed:

```bash
python -m pip install "executionkit[jsonschema]"
```

Even full JSON Schema validation verifies only the structure of the data, not
application authorization. Each tool must still validate paths, identifiers,
permissions, SQL inputs, shell inputs, and other domain rules before it performs
any action.

The `execute` callable must be **async** and must return a **string**, so convert any non-string results yourself.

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

The gate receives an `ApprovalRequest` whose `subject` is the tool name and whose `metadata["arguments"]` contains the parsed tool arguments, together with `metadata["tool_call_id"]` for correlation. When the gate denies a request, the loop does not execute the tool. Instead, it appends a bounded observation such as `Tool 'name' blocked by approval: reason` and allows the model to continue.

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

## Cost characteristics

- **`O(rounds)` LLM calls**, bounded by `max_rounds`. Each round consists of one
  completion, regardless of how many tools it calls.
- **Rounds are sequential.** Tool calls within one round execute concurrently,
  up to the `max_tool_calls_per_round` limit.
- **Context grows every round** unless `max_history_messages` is configured. A
  `summarizer` can add a summary of the removed messages to the active request.
- **Tool failures do not crash the loop.** Unknown tools, schema violations,
  timeouts, and exceptions return an error string as the observation, which
  gives the model an opportunity to recover.

## Errors

| Exception | Cause |
|-----------|-------|
| `TypeError` | Provider does not satisfy `ToolCallingProvider` (missing `supports_tools=True`). |
| `ValueError` | Invalid limits, both/neither of `prompt` and `messages`, or duplicate tool names. |
| `MaxIterationsError` | `max_rounds` exhausted without a final answer. Includes `cost` and `metadata`. |
| `BudgetExhaustedError` | `max_cost` exceeded mid-loop. |

## Security notes

- Never pass model-generated text to `eval()`, `exec()`, or a shell, and treat
  every tool argument as untrusted input.
- A tool exception returns only its class name to the model (for example,
  `"Tool 'X' failed: TimeoutError"`), not the exception message or traceback.
- Set short timeouts for network tools.

The [security policy](../security.md#tool-execution) describes what the loop
checks and which responsibilities remain with the caller.

## Source

[`executionkit/patterns/react_loop.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/react_loop.py)
