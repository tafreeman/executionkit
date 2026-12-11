# Provider setup

`Provider` sends:

```text
POST {base_url}/chat/completions
Authorization: Bearer {api_key}
Content-Type: application/json
```

Both the request and the response use the OpenAI chat-completions format. The
endpoint must return a `choices` array that contains message content, and it may
report token usage in either OpenAI-style or Anthropic-style fields.

ExecutionKit does not discover models or translate native provider formats, so
choose a model that the endpoint supports and test the capabilities you require.
Do not assume that an endpoint supports tools or streaming because it supports
basic chat completions.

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

Ollama exposes an OpenAI-compatible endpoint at the `/v1` path, so the
configuration needs only that base URL and an installed model:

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
[vLLM OpenAI-compatible server guide](https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html).

## llama.cpp

```python
provider = Provider(
    base_url="http://localhost:8080/v1",
    model="<server-model-id>",
)
```

For llama.cpp, the selected model also needs a compatible chat template. See the
[llama.cpp server documentation](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md#post-v1chatcompletions-openai-compatible-chat-completions-api).

## GitHub Models

GitHub Models uses the current `models.github.ai` inference endpoint, and it
expects model identifiers in the `publisher/model` format:

```python
provider = Provider(
    base_url="https://models.github.ai/inference",
    api_key=os.environ["GITHUB_TOKEN"],
    model="<publisher>/<model-name>",
)
```

The token needs permission to read models. See the
[GitHub Models quick start](https://docs.github.com/en/github-models/quickstart).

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

Anthropic's Messages API is different from the OpenAI chat-completions API. For
live requests, you can use an OpenAI-compatible gateway or write your own
`LLMProvider` adapter.

For offline fan-out workloads, ExecutionKit provides a separate native
integration, which is described in
[Anthropic Message Batches](../integrations/message-batches.md).

## Azure OpenAI

The native Azure OpenAI REST API uses deployment-specific URLs, an `api-version`
query parameter, and authentication formats that the default `Provider` does not
construct. Use an OpenAI-compatible gateway, or implement a custom `LLMProvider`
for the native API.

## Provider options

The `base_url` and `model` arguments are required, while `api_key`,
`default_temperature`, `default_max_tokens`, and `timeout` are optional. Their
defaults and meanings are documented in the
[configuration reference](../api/configuration.md#provider). Any `temperature`
or `max_tokens` value set at the pattern level overrides the provider defaults.

## Connection lifecycle

```python
async with Provider(
    base_url="https://api.openai.com/v1",
    api_key=os.environ["OPENAI_API_KEY"],
    model=os.environ["OPENAI_MODEL"],
) as provider:
    result = await provider.complete([{"role": "user", "content": "Hello"}])
```

When `httpx` is installed, `Provider` owns an `httpx.AsyncClient`. Leave the
`async with` block or call `await provider.aclose()` to close it.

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
schemas and parse tool calls correctly.

For streaming support, implement the separate `StreamingProvider.stream()`
protocol. The exact interfaces are documented in
[Providers and responses](../api/adapters.md).

## Security

- Store keys outside source code, and use HTTPS for remote
  endpoints.
- Treat `LLMResponse.raw` as unredacted provider data.
- Apply an endpoint allowlist in the calling application when users can
  influence `base_url`.

See the [security policy](../security.md) for the full list.
