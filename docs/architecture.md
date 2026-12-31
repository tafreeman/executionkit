# Architecture

ExecutionKit is an in-process Python library that provides bounded large language
model (LLM) call patterns, provider transport, usage accounting, and small
coordination helpers, while the calling application owns persistence, scheduling,
identity, authorization, and user interfaces. Read this page before you change a
module boundary or write your own pattern or provider.

## Package boundaries

```mermaid
flowchart TD
    App["Calling application"] --> Public["Public API"]
    Public --> Coordination["Kit, routing, plans, workflows, approvals"]
    Public --> Patterns["Patterns and pipe"]
    Coordination --> Patterns
    Patterns --> Engine["Retry, budgets, parsing, voting, concurrency"]
    Engine --> Protocols["Provider protocols and value types"]
    Patterns --> Protocols
    Protocols --> HTTP["OpenAI-compatible HTTP provider"]
    HTTP --> Endpoint["Configured model endpoint"]
    App --> Batch["Anthropic batch subpackage (executionkit.batches)"]
    App --> MCP["MCP stdio subpackage (executionkit.mcp)"]
```

Dependencies in this diagram point downward. The engine does not select providers
or own application state, and the patterns depend on the provider protocols rather
than on the concrete HTTP client, so you can pass them your own provider.

## Module map

Top-level modules:

| File | Responsibility |
|---|---|
| `executionkit/__init__.py` | Public exports, version, and synchronous wrappers. |
| `executionkit/_constants.py` | Shared internal defaults and limits. |
| `executionkit/_http_transport.py` | HTTP request preparation, stdlib/httpx transport, credential redaction, and status mapping. |
| `executionkit/_json_schema.py` | Shared stdlib-only Python type annotation to JSON Schema compiler used by tool and structured output schemas. |
| `executionkit/_redaction.py` | Credential redaction shared by transports, patterns, and batches. |
| `executionkit/_mock.py` | Scripted provider used by tests and examples. |
| `executionkit/_sse_stream.py` | Server-Sent Events framing and incremental stream delta decoding. |
| `executionkit/_tool_schema.py` | Stdlib-only function-to-`Tool` JSON Schema generation, docstring parsing, and sync/async wrapping. |
| `executionkit/types.py` | Result, usage, tool, callback, and enum types. |
| `executionkit/errors.py` | Exception hierarchy. |
| `executionkit/protocols.py` | Provider contract: `ToolCall`, `LLMResponse`, and the provider protocols. |
| `executionkit/provider.py` | OpenAI-compatible HTTP transport; re-exports the provider contract and error tree. |
| `executionkit/cost.py` | Mutable usage tracker and price arithmetic. |
| `executionkit/kit.py` | Session facade, conversation history, and cumulative usage. |
| `executionkit/compose.py` | Sequential `pipe()` execution. |
| `executionkit/routing.py` | Ordered provider selection rules. |
| `executionkit/planning.py` | Sequential named steps. |
| `executionkit/workflow.py` | Dependency-ordered steps, checkpoints, and resume. |
| `executionkit/approval.py` | Approval requests, decisions, and timeout policy. |
| `executionkit/evals.py` | Deterministic eval cases, conversation scripts, and live-provider opt-in. |
| `executionkit/observability.py` | Trace callbacks, payload schema, and optional OpenTelemetry spans. |
| `executionkit/telemetry.py` | Per-call telemetry records and portable summaries built from trace events. |
| `executionkit/claude_sdk.py` | Claude Agent SDK transport; authenticates with a Claude subscription rather than an API key. |

Pattern modules:

| File | Responsibility |
|---|---|
| `executionkit/patterns/__init__.py` | Pattern package exports. |
| `executionkit/patterns/_accounting.py` | Budget checks, error cost attribution, truncation tracking, and trace accounting payloads. |
| `executionkit/patterns/_checkpoint.py` | Checkpoint execution, state serialization, and workflow resume cursor helpers. |
| `executionkit/patterns/_schema.py` | Stdlib dataclass/TypedDict JSON Schema conversion, duck-typed Pydantic v2 hydration, and raw JSON Schema validation. |
| `executionkit/patterns/_tool_dispatch.py` | Tool registry checks, argument schema validation, call caps, and error formatting. |
| `executionkit/patterns/_tool_sandbox.py` | Bounded tool execution policies, timeouts, truncation, and concurrent round runner. |
| `executionkit/patterns/base.py` | Checked provider calls, budgets, retry integration, and checkpoints. |
| `executionkit/patterns/consensus.py` | Concurrent sampling and exact normalized voting. |
| `executionkit/patterns/refine_loop.py` | Generate, evaluate, and revise loop. |
| `executionkit/patterns/react_loop.py` | Tool-call loop, validation, approvals, history limits, and tool execution. |
| `executionkit/patterns/structured.py` | JSON extraction, validation, and repair. |
| `executionkit/patterns/map_reduce.py` | Concurrent map calls followed by one reduce call. |

Engine modules:

| File | Responsibility |
|---|---|
| `executionkit/engine/__init__.py` | Engine package marker. |
| `executionkit/engine/convergence.py` | Score-threshold and patience-based stopping. |
| `executionkit/engine/json_extraction.py` | JSON extraction from plain or fenced model output. |
| `executionkit/engine/partial_json.py` | Stdlib incremental partial JSON parser for streaming structured snapshots. |
| `executionkit/engine/messages.py` | OpenAI-format message constructors. |
| `executionkit/engine/parallel.py` | Strict and resilient async gathering. |
| `executionkit/engine/rate_bucket.py` | Async token bucket and retry-after penalty. |
| `executionkit/engine/retry.py` | Retry classification and jittered backoff. |
| `executionkit/engine/voting.py` | Response normalization and vote tallying. |

MCP modules:

| File | Responsibility |
|---|---|
| `executionkit/mcp/__init__.py` | MCP package exports. |
| `executionkit/mcp/__main__.py` | `python -m executionkit.mcp` entry point. |
| `executionkit/mcp/_constants.py` | Supported protocol versions and server limits. |
| `executionkit/mcp/_demo_tools.py` | Fixed calculator and echo tools used by the server. |
| `executionkit/mcp/server.py` | JSON-RPC framing and stdio server lifecycle. |
| `executionkit/mcp/tools.py` | MCP tool definitions, argument checks, and pattern handlers. |

Batch integration modules:

| File | Responsibility |
|---|---|
| `executionkit/batches/__init__.py` | Opt-in Anthropic Message Batches subpackage exports. |
| `executionkit/batches/client.py` | Native Message Batches stdlib HTTP client, polling, and JSONL result parsing. |
| `executionkit/batches/fanout.py` | Offline `consensus_batch()` and `map_batch()` fan-out helpers. |

## Pattern call lifecycle

A normal pattern call follows this order:

1. Validate pattern arguments.
2. Build provider messages.
3. Check the remaining budget and reserve one LLM call.
4. Apply retry pacing, then call the provider.
5. Parse the response and record returned token usage.
6. Continue the pattern or build a `PatternResult`.
7. Emit trace events and checkpoints at documented boundaries.

Retry attempts repeat steps 3 through 5, so each failed attempt consumes a call
slot, although it normally adds no token usage because the provider did not return
any usage information.

## Concurrency and accounting

Concurrent calls within a pattern share one `CostTracker`. The budget check and
the call reservation happen with no `await` between them, so coroutines on one
event loop cannot race past the call limit. Token fields are enforced as
pre-dispatch checks, which means a response can cross a token limit, because its
usage is known only after it completes, and the next call is then blocked. See
[Execution controls](guides/execution-controls.md#call-and-token-budgets).

`CostTracker`, `TokenBucket`, `Kit`, and workflow state are not safe for concurrent
access from multiple operating-system threads, so use separate instances or add
application-level locking.

For rate limiting, `Kit(rate_limiter=...)` takes one token per top-level Kit
method, while `RetryConfig(rate_limit_strategy=...)` takes one token per
provider attempt. Use the configuration that matches the limit you are
enforcing.

## Provider boundary

The `LLMProvider` protocol requires a single async `complete()` method.
`ToolCallingProvider` extends it with an explicit tool-support marker, and
`StreamingProvider` adds a `stream()` method that returns an async iterator.
Streaming bypasses `with_retry()`: a partial stream cannot be replayed, so
`RetryConfig` does not apply to it, while budget checks, tracing and the `Kit`
rate limiter still do.

The concrete `Provider`:

- sends OpenAI-compatible chat-completions requests;
- accepts only `http` and `https` base URLs;
- does not follow redirects with `httpx`; the `urllib` fallback follows a 301,
  302, or 303 without the authorization header;
- redacts credential-like values from HTTP error text;
- uses `httpx` when installed and falls back to `urllib`; and
- does not translate native provider request formats.

The transport does not discover model capabilities, so provider and model
compatibility remain part of your configuration.

## Tool execution boundary

`react_loop()` treats model-requested tool calls as untrusted input, and it rejects
duplicate tool names at start. For each call it asks the configured `ApprovalGate`
first, so the approver sees the arguments before they are checked. An approved call
(or any call when no gate is set) is then checked against the registered tools and
validated, using full JSON Schema when `jsonschema` is installed, while a denied
call is never validated or run.

The loop applies a timeout, runs calls from one round concurrently, and truncates
each observation before adding it to the history. These checks do not replace
authorization inside a tool. See [ReAct tool loop](patterns/react-loop.md) and the
[security policy](security.md).

## State, checkpoints, and resume

Pattern checkpoints are observation callbacks, so any exception they raise is
logged and does not stop the pattern.

Workflow checkpoints hold the completed outputs and accumulated usage after each
ready batch, and the caller provides the persistence function. A resumed
workflow skips the step names that are already in `checkpoint.outputs`. Unlike
pattern checkpoints, exceptions from the workflow checkpoint callback propagate to
the caller. See [Workflows and approvals](guides/workflows.md#save-and-resume).

Checkpoint data can contain prompts, outputs, tool observations, and
application context. The caller is therefore responsible for access control,
encryption, retention, and schema migration.

## Value and mutation model

Public result types are frozen, slotted dataclasses that block field reassignment,
and metadata created by the library is generally wrapped in `MappingProxyType`.

This provides only shallow immutability, so a caller-supplied nested list or
mapping can remain mutable after it is placed inside another value. Copy
untrusted mutable inputs when you require a stable snapshot.

Three stateful helpers are intentionally mutable, because their job is to
accumulate information between calls:

- `CostTracker` accumulates counts;
- `TokenBucket` tracks refill time and penalties;
- `Kit` stores cumulative usage and conversation messages.

## Errors

All library exceptions derive from `ExecutionKitError`, and they can carry
partial `cost` and diagnostic `metadata`. The hierarchy is in the
[execution helper API](api/execution.md#exceptions).

Retry behavior depends on the exception type. By default, `RateLimitError` and
`ProviderError` are retryable, and `PermanentError` is not.

## Extension rules

Follow these rules when you add a provider or write your own pattern:

- Implement `LLMProvider` for another OpenAI-compatible transport or a test
  double.
- Implement the larger protocols only when the object actually supports tools
  or streaming.
- Write a pattern as an async function that returns `PatternResult` and uses
  the checked-call helpers for consistent retry, budget, trace, and cost
  behavior.
- Put branching, persistence, identity, and business authorization in the
  application.

Architecture changes that alter these boundaries should include an architecture
decision record (ADR) in [`docs/adr/`](adr/README.md).
