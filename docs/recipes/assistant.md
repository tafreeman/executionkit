---
tags:
  - recipe
  - tools
---

# Build a stateful tool-using assistant

This recipe builds a chat assistant that remembers the conversation and can call
your own functions as tools. `Kit.turn()` keeps an OpenAI-format message history
between calls, runs `react_loop` over it, executes any tools the model asks for, and
stores the returned transcript so the next turn continues from it.

```python
import asyncio
import json
import os

from executionkit import Kit, Provider, Tool


async def lookup_ticket(ticket_id: str) -> str:
    records = {
        "INC-1042": {"status": "resolved", "owner": "platform"},
        "INC-1077": {"status": "investigating", "owner": "payments"},
    }
    return json.dumps(records.get(ticket_id, {"status": "not_found"}))


ticket_tool = Tool(
    name="lookup_ticket",
    description="Return the current status and owner of an incident ticket.",
    parameters={
        "type": "object",
        "properties": {
            "ticket_id": {
                "type": "string",
                "description": "Incident identifier such as INC-1042.",
            }
        },
        "required": ["ticket_id"],
        "additionalProperties": False,
    },
    execute=lookup_ticket,
    timeout=5.0,
)


async def main() -> None:
    provider = Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    )

    async with Kit(provider) as kit:
        first = await kit.turn(
            "What is the status of INC-1042?",
            tools=[ticket_tool],
            max_rounds=4,
            max_tool_calls_per_round=2,
        )
        print(first.value)

        second = await kit.turn(
            "Which team owns it?",
            tools=[ticket_tool],
            max_rounds=4,
            max_tool_calls_per_round=2,
        )
        print(second.value)
        print(kit.usage)


asyncio.run(main())
```

The built-in `Provider` uses the OpenAI tool-calling wire format and sets
`supports_tools = True`. A custom provider has to satisfy `ToolCallingProvider` with
that flag set to `True`, or `Kit.turn()` raises `TypeError`.

## State and accounting

`kit.messages` holds the current transcript. A successful turn replaces it with the
messages `react_loop` returns, and a failed turn leaves it unchanged, so you can
retry the same turn, although any tool that already ran will run again. `kit.usage`
adds up successful calls made through the Kit, plus any partial cost an
`ExecutionKitError` carries. A turn that fails on a provider error adds nothing,
even if earlier rounds were billed. Calls you make directly through `kit.provider`
are not counted either.

The Kit keeps the transcript in memory only, so save `kit.messages` yourself if a
conversation has to survive a process restart. Treat the transcript as sensitive
data, because it can contain user input, model output, tool arguments and tool
results.

## Tool boundary

Tool schema validation checks the model's arguments, but it is not authorization.
A tool should still validate identifiers, enforce the caller's permissions, limit
side effects and return only the data the answer needs. Put an `ApprovalGate` in
front of any operation that changes something important.

Tools requested in the same round run concurrently, so one tool call cannot rely on
another call's side effects. Set a bounded timeout on every external operation, as
the example does for its tool with `timeout=5.0`.

## Test the conversation

Use `ConversationScript` for a fixed script of turns that need no tools. For a
conversation that uses tools, write an `EvalCase` that builds a `Kit`, runs the
turns and checks the final value or metadata. Run these tests against
`MockProvider`, and keep tests against a live provider explicit and opt-in.

See [ReAct loop](../patterns/react-loop.md) for the execution limits and
[Evaluation](../guides/evaluation.md) for test examples.
