# Anthropic Message Batches API

`executionkit.batches` is an opt-in subpackage whose `AnthropicBatchClient` and
two fan-out helpers call Anthropic's native Message Batches endpoint. Import
them from `executionkit.batches` rather than the root package; they do not go
through the live OpenAI-compatible `Provider` and do not need the Anthropic SDK.

::: executionkit.batches.AnthropicBatchClient

::: executionkit.batches.consensus_batch

::: executionkit.batches.map_batch

For configuration, polling and failure handling, read
[Anthropic Message Batches](../integrations/message-batches.md).
