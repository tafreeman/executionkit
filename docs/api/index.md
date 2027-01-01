# Public API index

Import public names from the package root, because internal modules can move in any
release. While the package is Alpha, public names can still change between minor
versions too.

```python
from executionkit import Provider, TokenUsage, consensus
```

Every name below comes from `executionkit.__all__`, and `scripts/check_doc_facts.py`
fails CI if an export is missing from this page. Import from an internal module only
when a guide names it as an extension point.

## Patterns

| Name | Purpose | Reference |
|---|---|---|
| `consensus` | Vote across independent completions. | [Patterns](core.md) |
| `refine_loop` | Generate, score, and revise. | [Patterns](core.md) |
| `react_loop` | Run a bounded model/tool loop. | [Patterns](core.md) |
| `stream_react_loop` | Stream a multi-round model/tool loop as typed events or live text deltas. | [Patterns](core.md) |
| `stream_structured` | Stream partial structured snapshots and a strictly validated final value. | [Patterns](core.md) |
| `structured` | Parse, validate, and repair JSON (supports `stream=True`). | [Patterns](core.md) |
| `pipe` | Pass one pattern result to the next. | [Patterns](core.md) |
| `map_reduce` | Map across inputs and reduce the results. | [Patterns](core.md) |
| `consensus_sync` | Synchronous wrapper for `consensus`. | [Patterns](core.md) |
| `refine_loop_sync` | Synchronous wrapper for `refine_loop`. | [Patterns](core.md) |
| `react_loop_sync` | Synchronous wrapper for `react_loop`. | [Patterns](core.md) |
| `structured_sync` | Synchronous wrapper for `structured`. | [Patterns](core.md) |
| `pipe_sync` | Synchronous wrapper for `pipe`. | [Patterns](core.md) |
| `map_reduce_sync` | Synchronous wrapper for `map_reduce`. | [Patterns](core.md) |

## Pattern values and protocols

| Name | Purpose | Reference |
|---|---|---|
| `PatternResult` | Completed pattern value, score, cost, and metadata. | [Patterns](core.md) |
| `StreamingPatternResult` | Async text and typed event stream with a live cost view. | [Patterns](core.md) |
| `TextDeltaEvent` | Incremental text delta emitted during a streaming round. | [Patterns](core.md) |
| `ToolCallEvent` | Completed tool call requested by the model in a streaming round. | [Patterns](core.md) |
| `ToolResultEvent` | Tool observation produced in a streaming round. | [Patterns](core.md) |
| `RoundCompleteEvent` | End-of-round summary event with finish reason and cumulative cost. | [Patterns](core.md) |
| `StructuredDeltaEvent` | Partial or strictly validated final structured snapshot emitted during streaming. | [Patterns](core.md) |
| `StreamEvent` | Union of typed events yielded by `StreamingPatternResult.event_stream`. | [Patterns](core.md) |
| `TokenUsage` | Input-token, output-token, and call counts. | [Patterns](core.md) |
| `Tool` | Registered async tool definition. | [Patterns](core.md) |
| `RunContext` | Read-only per-tool-call runtime dependency and metadata container. | [Patterns](core.md) |
| `tool` | Decorator converting a typed sync or async function into a `Tool`. | [Patterns](core.md) |
| `VotingStrategy` | `majority` or `unanimous`. | [Patterns](core.md) |
| `TerminationReason` | Reason a loop stopped. | [Patterns](core.md) |
| `Evaluator` | Async response-score callback type. | [Patterns](core.md) |
| `CheckpointCallback` | Loop checkpoint callback type. | [Patterns](core.md) |
| `PatternStep` | Callable protocol accepted by `pipe`. | [Patterns](core.md) |
| `TextPart` | Plain text content block for multimodal prompts. | [Patterns](core.md) |
| `ImagePart` | Image content block (`image_url`) from URL, bytes, or file path. | [Patterns](core.md) |
| `AudioPart` | Audio content block (`input_audio`) from bytes, file path, or URL. | [Patterns](core.md) |
| `DocumentPart` | Document content block (`file`) from URL, bytes, or file path. | [Patterns](core.md) |
| `ContentPart` | Union of typed multimodal content parts (`TextPart`, `ImagePart`, `AudioPart`, `DocumentPart`). | [Patterns](core.md) |
| `UserPrompt` | Prompt input type alias (`str` or sequence of `str` and `ContentPart`). | [Patterns](core.md) |

## Providers and responses

| Name | Purpose | Reference |
|---|---|---|
| `Provider` | OpenAI-compatible chat-completions HTTP client. | [Providers](adapters.md) |
| `LLMProvider` | Structural protocol for non-streaming providers. | [Providers](adapters.md) |
| `ToolCallingProvider` | Provider protocol with tool-call support. | [Providers](adapters.md) |
| `StreamingProvider` | Provider protocol with an async text stream. | [Providers](adapters.md) |
| `LLMResponse` | Parsed provider response. | [Providers](adapters.md) |
| `ToolCall` | Parsed model-requested tool call. | [Providers](adapters.md) |
| `MockProvider` | Scripted provider for tests. | [Providers](adapters.md) |
| `ClaudeAgentProvider` | Claude Agent SDK transport authenticated by a Claude subscription sign-in. | [Providers](adapters.md) |

## Session and execution controls

| Name | Purpose | Reference |
|---|---|---|
| `Kit` | Provider session with cumulative usage and optional conversation state. | [Execution helpers](execution.md) |
| `RetryConfig` | Retry count, delay, exception, and rate-limit policy. | [Execution helpers](execution.md) |
| `DEFAULT_RETRY` | Default retry configuration. | [Execution helpers](execution.md) |
| `TokenBucket` | Async call pacing and cooldown. | [Execution helpers](execution.md) |
| `CostTracker` | Mutable token and call accumulator. | [Execution helpers](execution.md) |
| `estimate_cost` | Apply caller-supplied token rates. | [Execution helpers](execution.md) |
| `ConvergenceDetector` | Score-threshold and stalled-progress detector. | [Execution helpers](execution.md) |
| `extract_json` | Extract a JSON object or array from model text. | [Patterns](core.md) |
| `parse_partial_json` | Parse incomplete or fenced streaming JSON into a partial dict or list. | [Patterns](core.md) |
| `validate_score` | Require a finite score in `[0.0, 1.0]`. | [Patterns](core.md) |
| `checked_complete` | Advanced budgeted/retried completion helper. | [Patterns](core.md) |
| `checked_stream` | Advanced budgeted/retried streaming helper. | [Patterns](core.md) |

## Routing, workflows, plans, and approval

| Name | Purpose | Reference |
|---|---|---|
| `FallbackProvider` | Stateless ordered failover across providers. | [Execution helpers](execution.md) |
| `RouteRule` | Named provider-selection predicate. | [Execution helpers](execution.md) |
| `Router` | Select a provider and optionally run a pattern. | [Execution helpers](execution.md) |
| `Step` | Named workflow step with dependencies. | [Execution helpers](execution.md) |
| `Workflow` | Run steps after their dependencies complete. | [Execution helpers](execution.md) |
| `WorkflowCheckpoint` | Workflow progress snapshot with `to_dict()` and `from_dict()`. | [Execution helpers](execution.md) |
| `WorkflowResult` | Workflow outputs and total usage. | [Execution helpers](execution.md) |
| `PlanStep` | Named ordered plan step. | [Execution helpers](execution.md) |
| `Plan` | Run plan steps in order. | [Execution helpers](execution.md) |
| `PlanResult` | Plan outputs and total usage. | [Execution helpers](execution.md) |
| `ApprovalRequest` | Proposed action sent to an approval callback. | [Execution helpers](execution.md) |
| `ApprovalDecision` | Approval result and reason. | [Execution helpers](execution.md) |
| `ApprovalGate` | Sync-or-async approval callback with timeout policy. | [Execution helpers](execution.md) |

## Tracing

| Name | Purpose | Reference |
|---|---|---|
| `TraceEvent` | Event kind and read-only payload. | [Execution helpers](execution.md) |
| `TraceCallback` | Sync-or-async event callback type. | [Execution helpers](execution.md) |
| `emit_trace` | Invoke a trace callback when present. | [Execution helpers](execution.md) |
| `CallRecord` | One logical LLM call reconstructed from correlated trace events. | [Execution helpers](execution.md) |
| `TraceCollector` | Trace callback building per-call records and portable run summaries. | [Execution helpers](execution.md) |

## Evaluation

| Name | Purpose | Reference |
|---|---|---|
| `EvalCase` | One run/check pair. | [Evaluation](evaluation.md) |
| `EvalResult` | One case result. | [Evaluation](evaluation.md) |
| `EvalReport` | Aggregate results and accuracy. | [Evaluation](evaluation.md) |
| `run_eval_suite` | Run cases in order. | [Evaluation](evaluation.md) |
| `Turn` | One checked conversation turn. | [Evaluation](evaluation.md) |
| `ConversationScript` | Ordered conversation turns. | [Evaluation](evaluation.md) |
| `run_conversation_script` | Evaluate a script with one `Kit`. | [Evaluation](evaluation.md) |
| `live_provider_from_env` | Build an opt-in live provider from environment variables. | [Evaluation](evaluation.md) |

## Opt-in subpackages

Offline Anthropic Message Batches and the stdio MCP server live in separate
opt-in subpackages outside top-level `executionkit.__all__`:

- `executionkit.batches` — offline native Message Batches client and fan-out
  helpers; see [Batch API](batches.md).
- `executionkit.mcp` — stdlib JSON-RPC MCP server over stdio; see
  [MCP server](../integrations/mcp.md).

## Exceptions

| Name | Meaning | Reference |
|---|---|---|
| `ExecutionKitError` | Base package exception. | [Execution helpers](execution.md) |
| `LLMError` | Base provider-call exception. | [Execution helpers](execution.md) |
| `RateLimitError` | HTTP 429 with `retry_after`. | [Execution helpers](execution.md) |
| `PermanentError` | Non-retryable provider error. | [Execution helpers](execution.md) |
| `ProviderError` | Retryable transport or provider error. | [Execution helpers](execution.md) |
| `PatternError` | Base pattern exception. | [Execution helpers](execution.md) |
| `BudgetExhaustedError` | A token or call budget blocked another attempt. | [Execution helpers](execution.md) |
| `ConsensusFailedError` | Unanimous consensus was not reached. | [Execution helpers](execution.md) |
| `MaxIterationsError` | A bounded loop ended without a final answer. | [Execution helpers](execution.md) |
| `ApprovalDeniedError` | A required approval was denied. | [Execution helpers](execution.md) |
| `ApprovalTimeoutError` | An approval timed out under the `raise` policy. | [Execution helpers](execution.md) |

## Package information

`__version__` is the installed package version.
