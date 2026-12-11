# Anthropic Message Batches API

These functions call Anthropic's native Message Batches endpoint with their own
client, so they do not go through the OpenAI-compatible `Provider` and do not need
the Anthropic SDK.

::: executionkit.batches.AnthropicBatchClient

::: executionkit.batches.consensus_batch

::: executionkit.batches.map_batch

For configuration, polling and failure handling, read
[Anthropic Message Batches](../integrations/message-batches.md).
