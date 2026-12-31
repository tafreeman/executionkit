<div align="center">

# ExecutionKit

**A small Python library that runs common LLM call patterns for you, with limits on cost, retries, and tool use.**

[![Python 3.11-3.13](https://img.shields.io/badge/python-3.11--3.13-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![PyPI](https://img.shields.io/pypi/v/executionkit)](https://pypi.org/project/executionkit/)
[![CI](https://github.com/tafreeman/executionkit/actions/workflows/ci.yml/badge.svg)](https://github.com/tafreeman/executionkit/actions/workflows/ci.yml)
[![Docs](https://img.shields.io/badge/docs-MkDocs-f59e0b)](https://tafreeman.github.io/executionkit/)

</div>

## What it is

ExecutionKit is a Python package that wraps calls to a large language model (LLM)
in a few ready-made patterns, such as "ask three times and take the most common
answer" or "let the model call my tools until it has an answer". You call one
function, and it handles the iteration, retries, and usage accounting that you
would otherwise write yourself.

Each pattern has hard limits, so you can cap the number of calls, the tokens spent,
the number of loop rounds, and how long a tool may run. Every pattern returns the
answer together with what it cost.

The base package uses only the Python standard library, so installing it adds no
other packages to your project.

## Who it is for

Use ExecutionKit if you write Python code that calls an LLM and you want a tested
implementation of a common call pattern instead of writing the loop yourself. It
assumes your application already owns everything around the call, such as the web
server, database, and job queue.

It is not a good fit if you need retrieval or vector search, a long-running
job scheduler, a gateway that speaks every provider's native API, or a system
where several agents hand work to each other. See
[Limitations](#limitations-and-known-gaps).

## Key terms

- **LLM**: large language model, such as GPT or Claude.
- **OpenAI-compatible endpoint**: any server that accepts the same
  `POST /chat/completions` request as OpenAI, which includes the ones offered by
  Ollama, vLLM, llama.cpp, Groq, and Together AI.
- **Async**: Python code written with `async` and `await`. ExecutionKit's main
  functions are async, and each pattern also has a plain (synchronous) version.
- **Token**: the unit LLM providers use to measure and bill text.
- **Tool**: a Python function you let the model ask to run, such as "look up
  order status".
- **MCP**: Model Context Protocol, a standard way for AI apps to call tools
  on a separate server.

## What it does

ExecutionKit provides six call patterns, and each name links to a page covering its
parameters, cost characteristics, and exceptions:

| Function | What it does |
|---|---|
| [`consensus()`](https://tafreeman.github.io/executionkit/patterns/consensus/) | Asks the same question several times and returns the most common answer, with an agreement score. |
| [`refine_loop()`](https://tafreeman.github.io/executionkit/patterns/iterative-refinement/) | Writes an answer, scores it, and revises it until it reaches a target score or a round limit. |
| [`react_loop()`](https://tafreeman.github.io/executionkit/patterns/react-loop/) | Lets the model call tools you register, in a loop with limits, until it gives a final answer. ("ReAct" means reason, then act.) |
| [`structured()`](https://tafreeman.github.io/executionkit/patterns/structured/) | Gets JSON from the model, checks it with your validator, and asks the model to fix it if it fails. |
| [`pipe()`](https://tafreeman.github.io/executionkit/patterns/pipe/) | Feeds one pattern's result into the next and shares one budget across all of them. |
| [`map_reduce()`](https://tafreeman.github.io/executionkit/patterns/map-reduce/) | Runs one prompt over many inputs at the same time, then combines the results in one final call. |

The patterns cover the model calls themselves, and these helpers handle the
surrounding concerns, such as retries, rate limits, approval, and testing:

| Need | Use |
|---|---|
| Call an OpenAI-compatible endpoint | `Provider` |
| Plug in your own client | Any object that matches the `LLMProvider` protocol (no base class needed) |
| Keep running totals and a chat history | `Kit` |
| Retry failed calls | `RetryConfig` |
| Limit request rate | `TokenBucket` |
| Track and estimate cost | `TokenUsage`, `CostTracker`, `estimate_cost()` |
| Pick a provider per request | `Router`, `RouteRule` |
| Run steps in dependency order, with save and resume | `Workflow`, `Step`, `WorkflowCheckpoint` |
| Run steps in a fixed order | `Plan`, `PlanStep` |
| Require approval before a tool or step runs | `ApprovalGate` |
| Record what happened during a run | `TraceEvent`, `TraceCallback`, `TraceCollector` |
| Test prompts and patterns repeatably | `EvalCase`, `run_eval_suite()`, `ConversationScript` |
| Test without a network | `MockProvider` |

The full list of public names is in the
[API index](https://tafreeman.github.io/executionkit/api/).

## Quick start

### 1. Install

You need Python 3.11 or newer, and CI tests Python 3.11, 3.12, and 3.13 on Linux
and Windows.

```bash
python -m pip install executionkit
```

This installs the latest release from PyPI, which the `main` branch on GitHub can
be ahead of (see [Project status](#project-status)). Once it finishes, check that
Python can import the package:

```bash
python -c "import executionkit; print(executionkit.__version__)"
```

### 2. Try it without an API key

`MockProvider` returns canned answers, so you can run this without a network
connection and see what a result contains before you configure a real provider:

```python
from executionkit import MockProvider, consensus_sync

provider = MockProvider(responses=["FR"])
result = consensus_sync(provider, "Return only the ISO country code for France.", num_samples=3)

print(result.value)
print(result.score)
print(result.cost)
```

Output:

```text
FR
1.0
TokenUsage(input_tokens=0, output_tokens=0, llm_calls=3)
```

### 3. Call a real model

Next, set the `OPENAI_API_KEY` and `OPENAI_MODEL` environment variables, then run
the same prompt against a real endpoint:

```python
import asyncio
import os

from executionkit import Provider, consensus


async def main() -> None:
    async with Provider(
        base_url="https://api.openai.com/v1",
        api_key=os.environ["OPENAI_API_KEY"],
        model=os.environ["OPENAI_MODEL"],
    ) as provider:
        result = await consensus(
            provider,
            "Return only the ISO country code for France.",
            num_samples=3,
        )
        print(result.value)
        print(result.metadata["agreement_ratio"])
        print(result.cost)


asyncio.run(main())
```

When all three samples agree, the expected output looks like this, with token
counts that depend on the model:

```text
FR
1.0
TokenUsage(input_tokens=..., output_tokens=..., llm_calls=3)
```

To use a local model with Ollama instead, change only the provider, and leave out
the API key because none is needed:

```python
provider = Provider(base_url="http://localhost:11434/v1", model="llama3.2")
```

There are more runnable scripts in [`examples/`](examples/), and the
[quick start guide](https://tafreeman.github.io/executionkit/getting-started/quickstart/)
walks through the other patterns.

## Usage

### What every pattern returns

Every pattern returns a `PatternResult` with the same four fields, so your
application reads the answer and its cost the same way for each one:

```python
result.value     # the answer
result.score     # a score, if the pattern makes one (for example, agreement ratio)
result.cost      # TokenUsage(input_tokens, output_tokens, llm_calls)
result.metadata  # read-only extra details; each pattern page lists its keys
```

`llm_calls` counts every request sent, including retries, so three samples cost
three calls only if none of them was retried.

### Async and sync

The main functions are async, so you call them with `await consensus(...)`. Each
pattern also has a `_sync` version for plain scripts, such as `consensus_sync()`
and `map_reduce_sync()`. The `_sync` versions raise `RuntimeError` if an event loop
is already running, for example inside Jupyter or an async web handler, so use
`await` there.

### Set limits

Pass `max_cost` to give a pattern a budget for input tokens, output tokens, and
calls:

```python
from executionkit import TokenUsage

result = await consensus(
    provider,
    "Is 7 prime? Answer yes or no.",
    num_samples=5,
    max_cost=TokenUsage(input_tokens=2000, output_tokens=500, llm_calls=5),
)
```

Once recorded usage reaches a limit, the pattern raises `BudgetExhaustedError`
instead of sending the next call. Token counts are known only after a response
arrives, so a single response can cross a token limit before the next call is
blocked. See [Limitations](#limitations-and-known-gaps) for what happens when
several concurrent calls hit the budget at once.

### Retries

By default, a failed call is retried up to 3 more times (4 attempts in all), with a
random, growing wait between tries. Rate-limit errors (HTTP 429), server errors
(5xx), and network errors are retried, while client errors such as 400, 401, 403,
and 404 are not. After a 429, the wait is at least the server's `Retry-After`
value, capped at 300 seconds (0.5.0 and later). Pass `retry=RetryConfig(...)` to
change any of this.

`RetryConfig.max_retries` changed meaning in 0.4.0, so check your configuration if
you are upgrading from 0.3.0 or earlier:

| Version | `max_retries=3` means |
|---|---|
| 0.3.0 and earlier | 3 attempts in total |
| 0.4.0 and later | 1 first try + 3 retries = 4 attempts |

To keep the old number of calls after upgrading, subtract one from each
`max_retries` value. `max_retries=0` still means one attempt, and a negative value
now raises `ValueError`. The details are in the
[0.4.0 changelog](CHANGELOG.md#040---2026-09-23).

### Tools in `react_loop()`

`react_loop()` only runs the `Tool` objects you pass in, and it treats every tool
call the model requests as untrusted input. Around those calls, it:

- rejects two tools with the same name, before the first model call (0.4.0
  and later);
- checks the model's arguments against the tool's JSON Schema (a standard
  format for describing JSON), using a built-in checker for a common subset and
  rejecting schemas outside that subset unless you install the `jsonschema`
  extra;
- applies a timeout to each tool;
- caps calls per round, rounds per run, and the length of each tool result;
- asks an optional `ApprovalGate` before the tool runs; and
- turns a tool's exception into a short message that names only the error
  type, not the error text or stack trace.

These checks guard the line between the model and your tools, but they do not
sandbox your tool's own code, which runs with the permissions of your process. Run
untrusted tool code in a separate process or container.

### Providers

`Provider` is the built-in client, and it sends `POST {base_url}/chat/completions`
with a bearer token. You set `base_url`, `model`, and, if the endpoint requires
authentication, `api_key`. The optional settings and their defaults are:

| Setting | Default |
|---|---|
| `api_key` | `""` (no auth header is sent) |
| `default_temperature` | `0.7` (`None` omits `temperature` when unset) |
| `default_max_tokens` | `4096` (`None` omits token limit when unset) |
| `timeout` | `120.0` seconds |
| `send_temperature` | `True` (`False` omits `temperature` on every request) |
| `max_tokens_param` | `"max_tokens"` (`"max_completion_tokens"` or `None`) |

`base_url` must start with `http://` or `https://`, and tool calling and streaming
work only if the endpoint returns the matching OpenAI-format fields. For reasoning
models that reject `temperature` or legacy `max_tokens` (such as OpenAI's o-series
and `gpt-6-luna`), configure `Provider(..., send_temperature=False, max_tokens_param="max_completion_tokens")`
(or `max_tokens_param=None`). The
[provider guide](https://tafreeman.github.io/executionkit/getting-started/providers/)
has setup for OpenAI, Ollama, vLLM, llama.cpp, Together AI, Groq, and Azure
OpenAI, and shows how to write your own provider.

## Optional extras

The base install needs nothing else, so add an extra only for the feature you need:

```bash
python -m pip install "executionkit[httpx]"       # faster HTTP with connection reuse
python -m pip install "executionkit[jsonschema]"  # full JSON Schema checks for tool arguments
python -m pip install "executionkit[otel]"        # OpenTelemetry tracing spans
python -m pip install "executionkit[claude]"      # Claude through a Claude subscription sign-in
```

`Provider` uses `httpx` automatically when it is installed, and falls back to the
standard library's `urllib` when it isn't.

## How it fits with other tools

- **MCP server.** `python -m executionkit.mcp` starts an MCP server over
  stdio (standard input and output), using only the standard library. It
  offers two tools: `consensus`, and a `react_loop` that can use only two
  built-in demo tools (a calculator and an echo), and MCP clients cannot register
  their own Python functions. Set `EXECUTIONKIT_BASE_URL` and
  `EXECUTIONKIT_MODEL` (and `EXECUTIONKIT_API_KEY` if needed) in the server's
  environment before starting it. See the
  [MCP guide](https://tafreeman.github.io/executionkit/integrations/mcp/).
- **Anthropic Message Batches (`executionkit.batches`).** `AnthropicBatchClient`,
  `consensus_batch()`, and `map_batch()` send many requests as one offline batch
  job through Anthropic's own API. This needs an Anthropic API key and is
  separate from `Provider` and the root `executionkit` surface. See the
  [Message Batches guide](https://tafreeman.github.io/executionkit/integrations/message-batches/).
- **Claude Agent SDK.** `ClaudeAgentProvider` (from the `claude` extra) reaches
  Claude through a Claude subscription sign-in instead of an API key, and it also
  needs the Claude Code CLI on your `PATH`. It does not support tool calling,
  so `react_loop()` rejects it. See the
  [Claude Agent SDK guide](https://tafreeman.github.io/executionkit/integrations/claude-agent-sdk/).
- **OpenTelemetry.** With the `otel` extra, each model call made by
  `Provider` is wrapped in an OpenTelemetry span, and your app picks the SDK and
  exporter.
- **Anthropic's live Messages API** is not OpenAI-compatible, so to use it with
  the patterns, go through an OpenAI-compatible gateway or write a small
  `LLMProvider` adapter.

The companion project
[agentic-runtime-platform](https://github.com/tafreeman/agentic-runtime-platform)
covers higher-level runtime needs, but ExecutionKit works on its own.

## Limitations and known gaps

Check these limitations before you rely on ExecutionKit in production:

- Everything runs in one process, without durable scheduling, distributed workers,
  or multi-agent handoff.
- It does not include retrieval, embeddings, vector storage, dashboards, spend
  management, or native adapters for every provider.
- `consensus()` compares text, not meaning. It only trims and collapses spaces
  before comparing, so "Paris" and "paris" count as different answers, and so do
  "Paris" and "The capital is Paris".
- Scores from `refine_loop()` are only as good as the scorer, and the default
  scorer is another model call, so do not use it alone for high-stakes decisions.
- `structured()` promises that the data parsed and passed your validator, but it
  does not check facts, so valid JSON can still be wrong.
- Token budgets trust the token counts the provider reports.
- `Kit.stream_consensus()` streams a single model call without voting.
  `Kit.stream_react_loop()` (and `stream_react_loop()`) supports multi-round
  streaming tool loops: iterate `result.event_stream` to consume typed
  `TextDeltaEvent`, `ToolCallEvent`, `ToolResultEvent`, and
  `RoundCompleteEvent` objects as each round runs, or iterate
  `result.text_stream` for backwards-compatible live text deltas across all
  rounds.
- Several failures at once can raise an `ExceptionGroup`, because `consensus()`,
  `map_reduce()`, and `Workflow` run calls concurrently. If any of them runs out
  of budget, you get a `BudgetExhaustedError` with the full group as its
  `__cause__`, and if they all fail with the same kind of error, you get that
  error. Only failures of different kinds, with no budget error among them, come as
  a Python `ExceptionGroup` holding each error. Release 0.4.0 raised a group
  whenever two or more failed together, so if you support it, catch with `except*`:

  ```python
  try:
      result = await consensus(provider, prompt, num_samples=5, max_cost=budget)
  except* BudgetExhaustedError:
      ...  # handles one budget error or a group of them
  ```

## Project status

- The version on PyPI is **0.5.0**, released 2026-12-18. Its development status is
  Alpha, so the API may still change between minor versions.
- If you are upgrading from 0.4.0, import `AnthropicBatchClient`,
  `consensus_batch`, and `map_batch` from `executionkit.batches`, because importing
  them from `executionkit` gives a `DeprecationWarning` in 0.5.0 and stops working
  in 0.6.0. The
  [0.5.0 changelog](CHANGELOG.md#050---2026-12-18) lists the other changes.
- `main` may have changes that are not released yet, and they are listed under
  "Unreleased" in [CHANGELOG.md](CHANGELOG.md). The
  [docs site](https://tafreeman.github.io/executionkit/) is built from
  `main`, so it can describe changes that are not on PyPI yet.
- To try `main` before a release:

  ```bash
  python -m pip install "git+https://github.com/tafreeman/executionkit.git"
  ```

- Test and coverage results for each change are in
  [CI](https://github.com/tafreeman/executionkit/actions/workflows/ci.yml).

## More documentation

- [Installation](https://tafreeman.github.io/executionkit/getting-started/installation/)
- [Quick start](https://tafreeman.github.io/executionkit/getting-started/quickstart/)
- [Provider setup](https://tafreeman.github.io/executionkit/getting-started/providers/)
- [Choosing a pattern](https://tafreeman.github.io/executionkit/patterns/)
- [Execution controls](https://tafreeman.github.io/executionkit/guides/execution-controls/)
- [Evaluation](https://tafreeman.github.io/executionkit/guides/evaluation/)
- [API index](https://tafreeman.github.io/executionkit/api/)
- [Architecture](https://tafreeman.github.io/executionkit/architecture/)
- [Security policy](SECURITY.md)
- [Changelog](CHANGELOG.md)

## Development

To work on ExecutionKit itself, install your checkout in editable mode with its
development dependencies, then run the checks below before you open a pull request:

```bash
python -m pip install -e ".[dev,docs]" pip-audit
python -m ruff check executionkit tests scripts
python -m ruff format --check executionkit tests scripts
python -m mypy --strict executionkit
python scripts/check_doc_facts.py
python scripts/check_lock_parity.py
python -m pytest -q
python -m mkdocs build --strict
```

`scripts/check_doc_facts.py` compares the documentation with the code (public
names, modules, pattern pages, and site navigation). See
[CONTRIBUTING.md](CONTRIBUTING.md) for platform setup and optional security checks.

## License

MIT. See [LICENSE](LICENSE).
