# ADR-014: Keep Anthropic Message Batches separate from live patterns

- Status: Accepted
- Date: 2026-07-03
- Updated: 2026-12-18

## Context

Large offline fan-out jobs can use Anthropic's native Message Batches API, whose
submission and polling flow differs from OpenAI-compatible live completions.

## Decision

Provide an opt-in `executionkit.batches` subpackage (mirroring
`executionkit.mcp`) containing a standard-library `AnthropicBatchClient` plus
`consensus_batch()` and `map_batch()`. Submit a batch, poll until it ends,
fetch JSONL results, restore request order by `custom_id`, and fail the
operation if any entry did not succeed.

Keep `executionkit.batches` out of top-level `executionkit.__all__` so the root
package surface stays focused on live `LLMProvider` patterns and controls, while
providing a PEP 562 `__getattr__` deprecation shim on `executionkit` for
backwards compatibility. The shim first ships in 0.5.0, because the names moved
after the 0.4.0 tag, and 0.6.0 removes it, so callers get one release of
warnings.

Reuse the same vote tallying as live consensus. Report returned token totals
and set `llm_calls` to the number of batch entries, not the number of polling
requests.

## Consequences

- Batch and live execution have separate, explicit transports.
- Callers choose the model, polling interval, and completion timeout.
- Partial batch success is not returned silently.
- The client supports this bounded Anthropic API only; it is not a native
  provider adapter for normal patterns.

## Rejected alternatives

Pretending batches use the chat-completions interface would hide incompatible
request and lifecycle semantics. Adding a provider SDK would conflict with the
base-install decision.
