# Anthropic Message Batches API

`AnthropicBatchClient` and its two helpers call Anthropic's native Message Batches
endpoint, so they do not go through the OpenAI-compatible `Provider` and do not
need the Anthropic SDK.

::: executionkit.batches.AnthropicBatchClient

::: executionkit.batches.consensus_batch

::: executionkit.batches.map_batch

For configuration, polling and failure handling, read
[Anthropic Message Batches](../integrations/message-batches.md).
