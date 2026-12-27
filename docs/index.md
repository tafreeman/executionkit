# ExecutionKit

ExecutionKit is an async Python library that runs common large language model
(LLM) call patterns for you, such as voting across several answers or letting the
model call your tools, with limits on calls, tokens, and retries. It runs inside
your own process and provides:

- six bounded call patterns;
- an HTTP client for OpenAI-compatible chat-completions endpoints;
- cost, retry, rate-limit, trace, approval, workflow, and checkpoint helpers;
- repeatable evaluation helpers; and
- optional MCP, Anthropic Message Batches, Claude Agent SDK, JSON Schema,
  HTTPX, and OpenTelemetry integrations.

The base package supports Python 3.11 through 3.13 and has no required third-party
runtime dependencies, so installing it adds nothing else to your environment.

!!! note "Release status"
    `pip install executionkit` installs the latest release from PyPI, while this
    site is built from `main`, so it can describe changes that are not on PyPI yet.
    Those changes are listed under "Unreleased" in
    [CHANGELOG.md](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md).

    Moving from 0.4.0? Import `AnthropicBatchClient`, `consensus_batch`, and
    `map_batch` from `executionkit.batches`, because the top-level names are
    deprecated and 0.6.0 removes them. The
    [0.5.0 changelog entry](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md#050---2026-12-18)
    lists the other changes, including the new cap on `Retry-After` waits.

    Moving from 0.3.0? Read that entry and the
    [0.4.0 changelog entry](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md#040---2026-09-23),
    which lists the changes and migration steps. The
    [`RetryConfig` reference](api/configuration.md#retryconfig) covers the
    behavior change most likely to affect you.

## Install and run

Install the package, set the `OPENAI_API_KEY` and `OPENAI_MODEL` environment
variables, and run this example, which asks a model the same question three times
and votes on the answers.

```bash
python -m pip install executionkit
```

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

When the three answers agree, you should see output with this shape, where only the
token counts depend on the endpoint:

```text
FR
1.0
TokenUsage(input_tokens=..., output_tokens=..., llm_calls=3)
```

For optional extras, see [Installation](getting-started/installation.md), and if you
use a different endpoint, see [Provider setup](getting-started/providers.md).

## Choose a pattern

Each pattern solves one kind of problem, so start from what you need the model to do:

| Need | Function | Guide |
|---|---|---|
| Compare exact answers from independent calls | `consensus()` | [Consensus](patterns/consensus.md) |
| Revise an answer until a score target or limit | `refine_loop()` | [Iterative refinement](patterns/iterative-refinement.md) |
| Let a model request registered tools | `react_loop()` | [ReAct tool loop](patterns/react-loop.md) |
| Parse, validate, and repair JSON | `structured()` | [Structured output](patterns/structured.md) |
| Pass one result into the next pattern | `pipe()` | [Pipe](patterns/pipe.md) |
| Process independent inputs, then combine them | `map_reduce()` | [Map-reduce](patterns/map-reduce.md) |

All six functions are async, and each one returns a `PatternResult` with these
fields:

- `value`: the output;
- `score`: an optional pattern-specific score;
- `cost`: input tokens, output tokens, and dispatched model-call attempts; and
- `metadata`: a read-only mapping documented by the pattern.

If your code does not already run an event loop, you can use the matching
`_sync` wrappers instead.

## Understand the limits

ExecutionKit makes specific guarantees rather than general claims about model
quality, so read the pattern page before you choose defaults for production code.

- `consensus()` compares normalized response text and does not judge meaning.
- `refine_loop()` is only as useful as its evaluator, and the built-in evaluator is
  model-based, so do not use it alone for high-impact decisions.
- `react_loop()` bounds and validates the model-to-tool boundary, but it does not
  isolate the Python tools you write.
- `structured()` guarantees the returned data parsed and passed your validator,
  which does not make the data factually correct.
- Token budgets use provider-reported counts, and call budgets count dispatched
  attempts, including retries.
- Streaming helpers stream one model generation, and they do not run the full
  consensus, map-reduce, structured-output, or tool-execution algorithms.
- `consensus()`, `map_reduce()`, and `Workflow` run calls concurrently. If several
  fail together and one of them is a `BudgetExhaustedError`, that error is raised
  directly with the group as its `__cause__`, while failures that differ and
  include no budget error surface as an `ExceptionGroup`. Release 0.4.0 raises an
  `ExceptionGroup` whenever two or more fail together, so use `except*` if you
  support it.

## Add execution controls

The patterns work on their own, and you can add these helpers as you need them:

| Task | API |
|---|---|
| Keep cumulative conversation and usage state | `Kit` |
| Retry selected errors | `RetryConfig` |
| Pace calls | `TokenBucket` |
| Select a provider | `Router`, `RouteRule` |
| Run dependency-ordered steps | `Workflow`, `Step` |
| Save and resume workflow progress | `WorkflowCheckpoint` |
| Run ordered steps | `Plan`, `PlanStep` |
| Approve work before it runs | `ApprovalGate` |
| Observe calls and steps | `TraceEvent`, `TraceCallback`, `TraceCollector` |
| Run repeatable checks | `EvalCase`, `EvalReport` |

Start with [Execution controls](guides/execution-controls.md),
[Workflows and approvals](guides/workflows.md),
[Evaluation](guides/evaluation.md), and [Streaming](guides/streaming.md).

## Use an integration

- [MCP server](integrations/mcp.md): exposes two package operations over
  stdio, without adding the Model Context Protocol (MCP) SDK as a dependency.
- [Anthropic Message Batches](integrations/message-batches.md): submits offline
  fan-out work through Anthropic's native batch API, separately from the
  OpenAI-compatible `Provider`.
- [Claude Agent SDK](integrations/claude-agent-sdk.md): reaches Claude through
  a Claude subscription sign-in instead of an API key.

You can also install optional extras for connection pooling, full JSON Schema
validation, or OpenTelemetry API spans, and without them the package uses its
standard-library path.

## Package boundary

ExecutionKit runs inside one Python process. It does not include retrieval,
embeddings, vector storage, persistent or distributed scheduling, dashboards,
spend management, native adapters for every model provider, or multi-agent
coordination, so use it inside a larger application that supplies the ones you
need. The [Architecture](architecture.md) page explains the module boundaries and
extension points.

## Reference

- [API index](api/index.md)
- [Configuration defaults](api/configuration.md)
- [Architecture decisions](adr/README.md)
- [Security policy](security.md)
- [Changelog](changelog.md)
- [Contributing](contributing.md)
