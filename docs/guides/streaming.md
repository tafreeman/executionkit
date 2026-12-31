# Streaming

ExecutionKit can stream provider generations as async iterators, so you can
show text, tool activity, and partial structured objects to a user as tokens
arrive. Patterns that need multiple complete samples before they can continue,
such as consensus voting or map-reduce, are not streamed.

## Stream one generation

```python
from executionkit import Kit

kit = Kit(provider)
result = await kit.stream_consensus(
    "Explain a Python context manager in two sentences."
)

async for chunk in result.text_stream:
    print(chunk, end="", flush=True)

print()
print(result.cost)
```

Despite its name, `stream_consensus()` does not run consensus voting. Voting needs
complete samples to compare, so the method streams a single call. The provider has
to satisfy `StreamingProvider`, and both streaming methods raise `TypeError` when it
does not.

`stream_react_loop()` runs the whole [ReAct loop](../patterns/react-loop.md) and
streams each round. Read `event_stream` to follow the tools as well as the text:

```python
from executionkit import TextDeltaEvent, ToolCallEvent, ToolResultEvent

result = await kit.stream_react_loop("What is the weather in Mobile?", [get_weather])
async for event in result.event_stream:
    if isinstance(event, TextDeltaEvent):
        print(event.delta, end="")
    elif isinstance(event, ToolCallEvent):
        print("calling", event.tool_call.name)
    elif isinstance(event, ToolResultEvent):
        print("result", event.content)
```

A `RoundCompleteEvent` ends each round. If you only want the text, read `text_stream`
instead. One result gives you one stream, so reading more than one view
(`text_stream`, `structured_stream`, or `event_stream`) raises `RuntimeError`.

Tools run as you read, with the same limits and approval gate as `Kit.react()`. The
loop raises `MaxIterationsError` when it reaches `max_rounds`.

## Stream structured outputs

Use `stream_structured()` (or `structured(..., stream=True)`) to receive
deduplicated partial JSON snapshots as tokens arrive, followed by a strictly
validated and hydrated final object:

```python
from dataclasses import dataclass
from executionkit import Kit


@dataclass
class Summary:
    title: str
    points: list[str]


kit = Kit(provider)
result = await kit.stream_structured(
    "Summarize Python context managers.",
    schema=Summary,
)

async for event in result.structured_stream:
    if event.is_final:
        summary = event.value  # validated Summary instance
    else:
        partial = event.value  # partial dict snapshot as fields complete
```

Each `StructuredDeltaEvent` carries `value`, `is_final`, `attempt`, and `round`.
Intermediate snapshots (`is_final=False`) are produced by ExecutionKit's
zero-dependency stdlib partial JSON parser and never run custom `validator`
callbacks. Full strict schema validation, hydration, and custom `validator`
checks run only on the complete payload before emitting the final event with
`is_final=True`. If validation fails, repair attempts stream with an
incremented `attempt` counter so your UI can reset its partial state.

`stream_react_loop()` and `Kit.stream_react_loop()` accept the same `schema`,
`schema_name`, `strict`, `response_format`, `validator`, and
`max_output_retries` parameters as `react_loop()`. Tool rounds emit
`ToolCallEvent` and `ToolResultEvent` as usual, and non-tool rounds stream
`StructuredDeltaEvent` snapshots until the validated final answer completes.

## Streams are never retried

Streaming ignores `RetryConfig`. A partial stream cannot be replayed, so a failed
stream raises its error to you instead of retrying. The `Kit` rate limiter still
paces the call. See [Execution controls](execution-controls.md).

## Cost is final after consumption

`StreamingPatternResult.cost` is a live view of recorded usage, and providers
normally report final token counts only at the end of the stream, so read `cost`
after the `async for` loop has finished.

When you stream through `Kit`, the stream's usage is added to `kit.usage` when
iteration ends or the iterator is closed. To stop early, leave the loop and call
`await result.text_stream.aclose()`. If a provider does not send a final usage
frame, the token counts stay at zero even though the call itself is counted.

## Unsupported pattern flags

`map_reduce()` accepts a `stream` argument but raises `ValueError` when it is
`True`, because the reduce call needs every mapped output. `structured()`
supports `stream=True` with any `StreamingProvider` (raising `TypeError` for a
non-streaming provider). `consensus()`, `refine_loop()`, `react_loop()`, and
`pipe()` have no stream flag, so use their normal return values (or
`stream_react_loop()` / `stream_structured()`) when you need streaming.

## Provider requirements

A streaming adapter must satisfy `StreamingProvider`. Its `stream()` is a plain method
that returns an async iterator, so you call it without `await`.

```python
from collections.abc import AsyncIterator


def stream(
    messages,
    *,
    temperature=None,
    max_tokens=None,
    tools=None,
    usage_sink=None,
    **kwargs,
) -> AsyncIterator[str]:
    ...
```

The built-in `Provider` parses OpenAI-format server-sent events, but endpoints differ
in what they send. Test your endpoint for normal text deltas, the provider's end
marker, a final usage frame, timeout and cancellation, HTTP 429 and server errors,
and malformed event data.

## Tool-using applications

Text from an early round is not the answer, because the model wrote it before it saw
the tool results. The answer is the text of the round whose `RoundCompleteEvent` has
`has_tool_calls=False`.

`Kit.turn()` has no streaming form. To show progress while it runs, pass a trace
callback.

A custom adapter that supports tools reports them at the end of its stream, as the
`tool_calls` of the `LLMResponse` it appends to `usage_sink`.

## Related

- [Conversational assistant recipe](../recipes/assistant.md)
- [Providers and responses](../api/adapters.md)
- [Execution controls](execution-controls.md)
