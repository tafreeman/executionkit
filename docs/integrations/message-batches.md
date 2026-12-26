# Anthropic Message Batches

ExecutionKit has its own client for Anthropic's Message Batches API, which runs many
requests as one asynchronous job. Use it for offline fan-out work where you can wait
for the batch to finish instead of getting an answer immediately.

This integration lives in the opt-in `executionkit.batches` subpackage, separate
from `Provider` and the root `executionkit` surface. `Provider` calls an
OpenAI-compatible chat endpoint live, while `AnthropicBatchClient` calls
Anthropic's native batch endpoints, so the two do not share configuration.

## Create a client

```python
import os

from executionkit.batches import AnthropicBatchClient

client = AnthropicBatchClient(os.environ["ANTHROPIC_API_KEY"])
```

The default base URL is `https://api.anthropic.com`. The client pins the
`anthropic-version` header it was written against and runs the standard library's
`urllib` in a worker thread, so it needs no Anthropic SDK and no extra dependency.

Import these names from `executionkit.batches`. Since 0.5.0, importing them from
the top-level `executionkit` package gives a `DeprecationWarning`, and 0.6.0
removes those top-level names.

## Batch consensus

```python
from executionkit.batches import consensus_batch

result = await consensus_batch(
    client,
    model="<anthropic-model-id>",
    prompt="Return only the ISO country code for France.",
    num_samples=5,
    strategy="majority",
    poll_interval=5.0,
    timeout=1_800.0,
)

print(result.value)
print(result.metadata["agreement_ratio"])
print(result.metadata["batch_id"])
print(result.cost)
```

`consensus_batch()` submits `num_samples` identical prompts in one batch and votes on
the answers with the same vote function as live `consensus()`, which compares answers
after it trims them and collapses runs of whitespace. The two give the same result for
the same set of answers.

`consensus_batch()` always sends `temperature`, which defaults to `0.9`. Some newer
Claude models reject a request that sets it with a 400 error, so check the model's page
in [Anthropic's docs](https://platform.claude.com/docs) and pick one that accepts
`temperature`. `map_batch()` sends it only when you set it.

## Batch map

```python
from executionkit.batches import map_batch

result = await map_batch(
    client,
    model="<anthropic-model-id>",
    prompts=[
        "Summarize document A.",
        "Summarize document B.",
    ],
)

for response in result.value:
    print(response)
```

Responses come back in prompt order, even when the provider completes entries in a
different order. `map_batch()` only runs the map step and never sends a reduce
prompt, so combine the results in your own code.

## Polling and timeout

Both helpers create a batch, poll until the provider reports that it has ended,
fetch the result file and parse every expected entry. `poll_interval` sets the delay
between status checks (5 seconds by default), and `timeout` is the wall-clock limit
for waiting on the batch (1,800 seconds by default). Anthropic allows a batch up to
24 hours, so raise `timeout` for large jobs.

## Results host and gateways

`fetch_results()` sends your API key as the `x-api-key` header, so it refuses to
fetch a `results_url` whose scheme, host or port differs from the client's
`base_url`. It raises `ProviderError` and sends no request. Port comparison uses the
scheme's default, so `https://host` and `https://host:443` match.

If you point `base_url` at a gateway or proxy that serves batch results from a
second host, such as an object-storage URL, expose those results on the `base_url`
origin. A `results_url` on any other origin fails, even when that host is yours.

## Failure behavior

The helpers return all results or none. Any entry that did not succeed, a missing
or duplicate `custom_id`, a missing batch ID or result URL, a result URL on a
different origin than `base_url`, and a polling timeout each raise `ProviderError`,
and HTTP 429 raises `RateLimitError` with `retry_after`. When any entry fails, the
successful entries are not returned either, so your code cannot mistake an
incomplete set for a complete one.

`result.cost.llm_calls` is the number of batch entries, not the number of HTTP poll
requests, and input and output tokens are summed across entries.

## Choose live or batch

| Need | Use |
|---|---|
| Interactive response latency | `consensus()` with a live provider |
| Provider-independent OpenAI-compatible endpoint | `consensus()` or `map_reduce()` |
| Offline Anthropic fan-out | `consensus_batch()` or `map_batch()` |
| A full map and reduce on a live endpoint | `map_reduce()` |

## Related

- [Batch API reference](../api/batches.md)
- [ADR-014](../adr/014-message-batches.md)
- [Consensus](../patterns/consensus.md)
- [Map-reduce](../patterns/map-reduce.md)
