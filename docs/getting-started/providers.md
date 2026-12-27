# Provider setup

`Provider` is the built-in HTTP client for OpenAI-compatible endpoints. This page
shows how to configure it for common ones and how to write a custom provider for
anything else. For every call, `Provider` sends:

```text
POST {base_url}/chat/completions
Authorization: Bearer {api_key}
Content-Type: application/json
```

Both the request and the response use the OpenAI chat-completions format. The
endpoint must return a `choices` array that contains message content, and it may
report token usage in either OpenAI-style or Anthropic-style fields.

ExecutionKit does not discover models or translate native provider formats, so
choose a model the endpoint supports and test the features you need. Do not assume
that an endpoint supports tools or streaming because it supports basic chat
completions.

`Provider` sends `temperature` and `max_tokens` with every request, and you
cannot turn either one off. A model that rejects one of them answers with HTTP
400, which raises `PermanentError`. OpenAI's o-series is one example, because it
[does not accept `max_tokens`](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).
Another is `gpt-6-luna`, the
[listed replacement](https://developers.openai.com/api/docs/deprecations) for
`gpt-4o-mini`, which OpenAI shuts down on 2027-01-14. It
[reasons at `medium` effort by default](https://developers.openai.com/api/docs/models/gpt-6-luna),
and OpenAI says to
[remove `temperature`](https://developers.openai.com/api/docs/guides/deployment-checklist)
unless the effort is `none`. To use such a model, go through a gateway that drops
the field or write a [custom provider](#custom-provider).

## OpenAI

```python
import os

from executionkit import Provider

provider = Provider(
    base_url="https://api.openai.com/v1",
    api_key=os.environ["OPENAI_API_KEY"],
    model=os.environ["OPENAI_MODEL"],
)
```

## Ollama

Ollama exposes an OpenAI-compatible endpoint at `/v1`:

```python
provider = Provider(
    base_url="http://localhost:11434/v1",
    model="<installed-model>",
)
```

See the
[Ollama OpenAI-compatibility guide](https://docs.ollama.com/api/openai-compatibility).

## vLLM

```python
provider = Provider(
    base_url="http://localhost:8000/v1",
    api_key=os.environ.get("VLLM_API_KEY", ""),
    model="<served-model-id>",
)
```

See the
[vLLM OpenAI-compatible server guide](https://docs.vllm.ai/en/latest/serving/online_serving/openai_compatible_server/).

## llama.cpp

```python
provider = Provider(
    base_url="http://localhost:9931/v1",
    model="<server-model-id>",
)
```

Current `llama-server` builds listen on port 9931, and older ones use 8080, so if
you start the server with `--port`, use that number instead. The selected model
also needs a compatible chat template, as described in the
[llama.cpp server documentation](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#post-v1chatcompletions-openai-compatible-chat-completions-api).

## GitHub Models

GitHub [retired GitHub Models](https://docs.github.com/en/github-models/quickstart)
on 2026-07-30, so its inference endpoint no longer works for any customer. Use
another endpoint on this page.

## Together AI

```python
provider = Provider(
    base_url="https://api.together.ai/v1",
    api_key=os.environ["TOGETHER_API_KEY"],
    model="<provider>/<model-name>",
)
```

See [Together AI OpenAI compatibility](https://docs.together.ai/docs/inference/openai-compatibility).

## Groq

```python
provider = Provider(
    base_url="https://api.groq.com/openai/v1",
    api_key=os.environ["GROQ_API_KEY"],
    model="<model-id>",
)
```

See [Groq OpenAI compatibility](https://console.groq.com/docs/openai).

## Anthropic

Anthropic's Messages API is different from the OpenAI chat-completions API, so
`Provider` cannot call it directly. For live requests, you can use an
OpenAI-compatible gateway or write your own `LLMProvider` adapter. For offline
fan-out work, ExecutionKit has a separate native integration, described in
[Anthropic Message Batches](../integrations/message-batches.md).

## Azure OpenAI

Azure's v1 API accepts OpenAI-format requests without an `api-version`
parameter, so you can point `Provider` at your resource:

```python
provider = Provider(
    base_url="https://<resource-name>.openai.azure.com/openai/v1",
    api_key=os.environ["AZURE_OPENAI_API_KEY"],
    model="<deployment-name>",
)
```

This follows Microsoft's
[v1 API guide](https://learn.microsoft.com/azure/foundry/openai/api-version-lifecycle).
ExecutionKit's own tests do not cover Azure, so check it against your resource.

The older Azure API uses deployment-specific URLs and a required `api-version`
query parameter, which `Provider` does not construct. For that API, use an
OpenAI-compatible gateway or a custom `LLMProvider`.

## Provider options

`base_url` and `model` are required, while `api_key`, `default_temperature`,
`default_max_tokens`, and `timeout` are optional. Their defaults and meanings are in
the [configuration reference](../api/configuration.md#provider). Pattern-level
`temperature` and `max_tokens` override the provider defaults.

## Connection lifecycle

Use `Provider` as an async context manager, so that any open connections are closed
when your code finishes with it:

```python
async with Provider(
    base_url="https://api.openai.com/v1",
    api_key=os.environ["OPENAI_API_KEY"],
    model=os.environ["OPENAI_MODEL"],
) as provider:
    result = await provider.complete([{"role": "user", "content": "Hello"}])
```

When `httpx` is installed, `Provider` owns an `httpx.AsyncClient`, which closes when
you leave the `async with` block or call `await provider.aclose()`.

## Custom provider

You can pass a pattern any object that implements the `LLMProvider.complete()`
signature, as in this example:

```python
from collections.abc import Sequence
from types import MappingProxyType
from typing import Any

from executionkit import LLMResponse


class MyProvider:
    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        # Call the provider and translate its response here.
        return LLMResponse(
            content="translated response",
            usage=MappingProxyType(
                {"input_tokens": 10, "output_tokens": 3}
            ),
        )
```

To work with `react_loop()`, the adapter must also set `supports_tools = True`
and return `ToolCall` objects. Set that flag only when the adapter can send tool
schemas and parse tool calls correctly. For streaming support, implement the separate
`StreamingProvider.stream()` protocol. The exact interfaces are documented in
[Providers and responses](../api/adapters.md).

## Security

- Store keys outside source code, and use HTTPS for remote endpoints.
- Treat `LLMResponse.raw` as unredacted provider data.
- Apply an endpoint allowlist in the calling application when users can
  influence `base_url`.

See the [security policy](../security.md) for the full list.
