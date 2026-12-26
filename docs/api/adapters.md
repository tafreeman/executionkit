# Providers and responses

This page covers the built-in HTTP client, the protocols a custom provider has to
satisfy, and the response types every pattern works with.

## Built-in HTTP client

`Provider` appends `/chat/completions` to `base_url`, sends OpenAI-format JSON and
parses OpenAI-format responses, so it works with any endpoint that speaks that
format. It uses the standard library's `urllib` in the base install and switches to
a pooled `httpx.AsyncClient` when the `httpx` extra is installed.

::: executionkit.provider.Provider

## Claude subscription transport

`ClaudeAgentProvider` needs the `claude` extra and the Claude Code CLI. Without
the extra, the constructor raises `ImportError`. It does not support tool calls.
For setup and limits, read
[Claude Agent SDK](../integrations/claude-agent-sdk.md).

::: executionkit.claude_sdk.ClaudeAgentProvider

## Provider protocols

These are structural protocols, so a custom provider does not need to inherit from
them, but its methods and attributes must have compatible signatures.

::: executionkit.provider.LLMProvider

::: executionkit.provider.ToolCallingProvider

::: executionkit.provider.StreamingProvider

At runtime, a `@runtime_checkable` protocol only checks that the required
attributes exist and does not validate the full type signature, so run a static
type checker and integration tests against a custom adapter.

Set `supports_tools = True` only when the adapter can send OpenAI-format tool
schemas and parse tool calls. `react_loop()`, `Kit.react()` and `Kit.turn()` reject
a provider when the flag is absent or not `True`.

## Response types

::: executionkit.provider.LLMResponse

::: executionkit.provider.ToolCall

`LLMResponse.raw` is the unredacted provider payload. ExecutionKit never puts it
in its own trace events, but if your code logs or traces it, you have to redact it
first.

`LLMResponse.usage` accepts either the OpenAI token field names
(`prompt_tokens` and `completion_tokens`) or the Anthropic-style names
(`input_tokens` and `output_tokens`). A missing field counts as zero, and a
boolean, negative or implausibly large count raises `ProviderError` when you read
the `input_tokens` or `output_tokens` property.

## Test provider

::: executionkit._mock.MockProvider

`MockProvider` returns scripted responses in order, cycling when the list runs out,
and records each call, so tests run without network access. Import it from the
package root.

```python
from executionkit import MockProvider

provider = MockProvider(responses=["draft", "final"])
```

## Adapter checklist

A custom adapter should do the following, so that patterns, retries and cost
tracking behave the same way they do with the built-in `Provider`.

1. Accept OpenAI-format message dictionaries.
2. Translate pattern options such as `temperature`, `max_tokens` and `tools`.
3. Return `LLMResponse`.
4. Translate provider tool calls into `ToolCall`.
5. Report token usage when the provider returns it.
6. Map retryable and non-retryable failures to the matching ExecutionKit
   exception (`RateLimitError`, `ProviderError` or `PermanentError`), because
   the retry logic decides what to retry by exception type.
7. Test basic calls, tools, streaming, cancellation, timeouts and malformed
   responses separately.

See [Provider setup](../getting-started/providers.md) for a complete custom
adapter skeleton.
