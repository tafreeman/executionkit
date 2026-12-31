# Claude Agent SDK (subscription sign-in)

`ClaudeAgentProvider` runs ExecutionKit's provider-agnostic patterns against
Claude, authenticating with a **Claude subscription sign-in** instead of an API
key. It is the only transport in the library that requires neither
`ANTHROPIC_API_KEY` nor an OpenAI-compatible endpoint, and it shipped with the
`claude` extra in **0.4.0** (2026-09-23). See the
[0.4.0 changelog entry](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md#040---2026-09-23).

[ADR-016](../adr/016-claude-agent-sdk-transport.md) explains why an SDK
dependency is allowed for this transport even though
[ADR-004](../adr/004-zero-runtime-dependencies.md) keeps the base install
dependency-free.

## Install

```bash
pip install 'executionkit[claude]'
```

The extra also requires the Claude Code command-line interface (CLI) on `PATH`,
and you need to sign in to it once:

```bash
claude
```

pip cannot express that machine-level prerequisite, so if the CLI is missing, the
provider raises `PermanentError` with the install instruction. The CLI resolves
credentials entirely, and ExecutionKit never reads, stores, or forwards them.

### If your process already has an API key

The SDK spawns the CLI with the environment `{**os.environ, **options.env}`. As
a result, a process that has `ANTHROPIC_API_KEY` set (as one using
`AnthropicBatchClient` often does) would hand that key to the CLI. The call
would then bill the API account instead of the subscription, and it would fail
if the key is invalid or unfunded.

`ClaudeAgentProvider` therefore blanks `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` in the CLI subprocess. It blanks the variables because
`options.env` can only override a variable, not unset it, and the CLI treats an
empty value as absent. If you intend to bill an API key, pass it in `env`, which
is applied after the variables are blanked:

```python
provider = ClaudeAgentProvider(env={"ANTHROPIC_API_KEY": "sk-ant-..."})
```

## Use

```python
import asyncio

from executionkit import ClaudeAgentProvider, consensus

provider = ClaudeAgentProvider(model="claude-opus-5", effort="high")

result = asyncio.run(
    consensus(provider, "Is 1024 a power of two? Answer yes or no.", num_samples=3)
)
print(result.value)
```

`ClaudeAgentProvider` satisfies the `LLMProvider` and `StreamingProvider`
protocols, so you can use it with `consensus()`, `refine_loop()`,
`map_reduce()`, `structured()`, `pipe()`, `Kit`, and the streaming helpers in the
same way as `Provider`.

## What this transport cannot do

The Agent SDK is an agent harness, not a raw completions endpoint, so three
ExecutionKit controls have no equivalent:

| ExecutionKit input | Behaviour | Use instead |
|---|---|---|
| `temperature` | Warns; no sampling control exists | `effort` |
| `max_tokens` | Warns; the harness bounds by turns and spend | `max_budget_usd` |
| `tools` | Raises `PermanentError` | `Provider` for `react_loop()` |

Every built-in pattern passes both `temperature` and `max_tokens`, so expect both
warnings when you use one with this provider.

This matters most for two of the patterns:

- **`consensus()` is weaker evidence here.** Sample diversity normally comes
  from temperature. Over this transport, samples vary only through the model's
  own nondeterminism, so a unanimous vote tells you less than the same vote over
  `Provider`.
- **`react_loop()` is unavailable.** The Agent SDK runs its own tools instead of
  returning tool calls for the caller to run. The provider does not set
  `supports_tools`, so `react_loop()` rejects it up front instead of failing
  mid-loop.

## Harness controls

The constructor arguments correspond to the SDK's own configuration options:

| Argument | Effect |
|---|---|
| `model` | Claude model id (default `claude-opus-5`) |
| `system_prompt` | Prepended ahead of any `system` turn in `messages` |
| `effort` | `low` \| `medium` \| `high` \| `xhigh` \| `max` |
| `thinking` | Extended-thinking config, passed through verbatim |
| `max_budget_usd` | Hard per-call spend ceiling |
| `max_turns` | Turn ceiling; `1` keeps the harness to a single completion |
| `cwd` | Working directory handed to the CLI |
| `env` | Extra CLI-subprocess environment, applied over the API-key scrub |
| `extra_options` | Escape hatch merged into `ClaudeAgentOptions` |

Every call is issued with an empty tool set and an empty allow-list, which means
that a completion has no filesystem, shell, or network side effects.

## Message translation

ExecutionKit uses OpenAI-style `messages`, while the harness accepts a prompt and a
system prompt. The provider therefore moves `system` turns into `system_prompt` and
passes a single user turn through verbatim. It renders a multi-turn history as a
labelled transcript, because the SDK's streaming-input mode accepts only *user*
messages and a prior assistant turn has no lossless representation.

## Usage and cost

`LLMResponse` already understands Anthropic's `input_tokens` / `output_tokens`
field names. Its `input_tokens` property adds cache reads and writes to the uncached
count, so it covers the whole prompt. The `total_cost_usd` value
reported by the harness is added to `usage`, and it is also set on the
OpenTelemetry span when the `[otel]` extra is installed.

## Rate limits

Subscription rate-limit windows are a failure mode that API keys do not have.
When a window is rejected, the provider raises `RateLimitError` with a
`retry_after` value derived from the reported reset time, so the standard retry
configuration handles it. Warning-level windows (`allowed_warning`) pass through
without interrupting the call.
