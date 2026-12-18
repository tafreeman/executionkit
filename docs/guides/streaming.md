# Streaming

ExecutionKit can stream one provider generation as an async iterator, so you can
show text to a user as it arrives. Patterns that need complete responses before they
can continue, such as voting or JSON validation, are not streamed.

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

`stream_react_loop()` also streams a single call.

```python
result = await kit.stream_react_loop("Write a short status update.")
async for chunk in result.text_stream:
    print(chunk, end="")
```

The method accepts `tools` so its signature matches `Kit.react()`, but it discards
them: the model never sees them and no tool runs.

## Streams are never retried

Streaming ignores `RetryConfig`. A partial stream cannot be replayed, so a failed
stream raises its error to you instead of retrying. The `Kit` rate limiter still
paces the call. See [Execution controls](execution-controls.md).

## Cost is final after consumption

`StreamingPatternResult.cost` is a live view of recorded usage, and providers
normally report final token counts only at the end of the stream, so read `cost`
after the `async for` loop has finished.

When you stream through `Kit`, the stream's usage is added to `kit.usage` when
iteration ends or the iterator is closed. If a provider does not send a final usage
frame, the token counts stay at zero even though the call itself is counted.

## Unsupported pattern flags

`structured()` and `map_reduce()` accept a `stream` argument but raise `ValueError`
when it is `True`, because parsing and validation need the complete text and the
reduce call needs every mapped output. `consensus()`, `refine_loop()`, `react_loop()`
and `pipe()` have no stream flag, so use their normal return values when you need
the complete pattern.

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

A turn that may need tools cannot be streamed, so handle it in three steps.

1. Run `Kit.turn()` or `react_loop()` to completion.
2. Report progress to the user through a trace callback.
3. Stream a later text-only generation only if the extra call is worth its cost.

Do not show a streamed draft as the answer of a tool loop that has not run, because
it was written without the tool results.

## Related

- [Conversational assistant recipe](../recipes/assistant.md)
- [Providers and responses](../api/adapters.md)
- [Execution controls](execution-controls.md)
