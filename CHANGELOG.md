# Changelog

All notable changes to this project are documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- The MCP server also answers clients on revision `2026-07-28`, which has no
  handshake. Clients that open with `initialize` see no change (ADR-017).
- OpenTelemetry spans for model calls carry the standard `gen_ai.*` attributes,
  as defined in the GenAI conventions v0.1.0. A failed call also sets
  `error.type`.
- `TokenUsage`, `CostTracker`, trace events and `TraceCollector.summary()` count
  cached input, cache-write and reasoning tokens. `estimate_cost()` takes
  `cached_input_rate` and `cache_write_rate`, and both default to `input_rate`.
- `react_loop()`, `Kit.react()` and `Kit.turn()` take `schema` and `validator`. They
  check the final answer, ask the model to repair one that fails, and return a typed
  value. `Kit.structured()` runs `structured()` and adds its usage to the kit's total.
- `stream_react_loop()` streams a tool loop. `StreamingPatternResult.event_stream`
  yields text, tool calls, tool results and round ends.
- A tool can take a `RunContext` parameter and receive whatever you pass as `deps=`
  to `react_loop()`, `stream_react_loop()`, `Kit.react()` or `Kit.turn()`, such as a
  database session. The model never sees the parameter, and `deps` stays out of
  traces, approval requests and checkpoints. A tool that needs it fails before the
  first model call when `deps` is missing.
- `stream_structured()`, `structured(stream=True)` and `stream_react_loop(schema=...)`
  send partial results while the model is still writing. The last event holds the
  validated value. `StreamingPatternResult.structured_stream` yields only these events.
- Prompts can carry images, audio and documents. Pass a list of strings and
  `ImagePart`, `AudioPart` or `DocumentPart` wherever a pattern or `Kit` method took a
  string. `ClaudeAgentProvider` still takes text only and raises `PermanentError` for
  the rest.

### Changed

- `structured(stream=True)` now streams. With a provider that cannot stream, it raises
  `TypeError`; it used to raise `ValueError` for every provider.
- When a provider reports Anthropic's cache fields, `LLMResponse.input_tokens`
  now includes cache reads and writes. Input budgets count those tokens too, so a
  call with a large cached prompt uses up its budget sooner.
- `Kit.stream_react_loop()` now sends its `tools` to the model and runs them. It used
  to ignore them and stream one call.
- A `StreamingPatternResult` stream can be read once. Starting a second loop over it
  raises `RuntimeError`, where it used to yield nothing.

### Security

- A failed model call no longer puts the exception's message and traceback on its
  span, because a provider's error text can quote the prompt.

### Deprecated

- The span attributes `llm.model`, `llm.input_tokens` and `llm.output_tokens`.
  They stay until at least 0.7.0.

## [0.5.0] - 2026-12-18

### Added

- Instrument the checked-call trace events with schema-v2 payloads and add a
  telemetry collector (`executionkit/telemetry.py`). `llm_call_start` /
  `llm_call_end` / `llm_call_error` now carry `schema_version`, a `call_id`
  correlating every physical attempt of one logical call, per-attempt
  `attempt_id`s, ISO-8601 dispatch timestamps and `duration_ms`, the requested
  *and* provider-served model names, `attempts`/`retry_count`, an explicit
  `budget_exhausted` flag separating budget refusals from provider failures,
  and `usage_reported` with `None` (never fabricated `0`) token counts when a
  provider returns no usage — streaming calls included. The new
  `TraceCollector` callback joins those events into per-call `CallRecord`s and
  renders a portable, JSON-safe `summary()`; per-call usage comes from each
  end event's own token keys, never from the cumulative `cost` tracker
  snapshot, and cost is computed only from caller-supplied rates over calls
  whose providers reported usage. Payloads are additive over the original
  keys, and the budget-check → `reserve_call()` no-await critical section is
  unchanged.
  This entry was listed under 0.4.0 by mistake; the module merged after the
  0.4.0 tag and first ships in 0.5.0.

### Deprecated

- Importing `AnthropicBatchClient`, `consensus_batch` or `map_batch` from the
  top-level `executionkit` package now emits `DeprecationWarning`. Import them
  from `executionkit.batches` instead; the top-level names will be removed in
  0.6.0.

### Fixed

- `AnthropicBatchClient.fetch_results` sent the `x-api-key` header to whatever
  host a batch's `results_url` named. It now raises `ProviderError` when the
  URL's scheme, host or port differs from `base_url`, and sends no request.
- A server-supplied `Retry-After` was honoured without limit, so
  `RateLimitError(retry_after=1e9)` made `with_retry` sleep for 1e9 seconds and
  drain the rate bucket for as long. `RetryConfig` has a new
  `max_retry_after` field (default 300 seconds) that caps both.
- `react_loop` tool arguments declared `integer` in the JSON Schema now accept an
  integral float such as `3.0` (valid under JSON Schema draft 6+); `3.5` and
  booleans are still rejected.
- `extract_json` (and so `structured`) gave up at the first unclosed `[` or `{`
  (`Step [1 of 2: {"a": 1}` raised `ValueError`), and returned a leading
  citation such as `[1]` instead of the object after it
  (`See [1]: {"answer": 2}`). It now skips an unclosed opener, and a list of bare
  scalars yields to a later object.
- `react_loop` tools with a nullable parameter (list-valued JSON Schema `type`,
  such as `["string", "null"]`) no longer fail every call with a `TypeError`.
- `react_loop` argument checks raised `AttributeError` on a boolean property
  subschema (`"properties": {"x": true}`) and `TypeError` on a dict-valued
  `type`. Tier A now leaves those to the full validator or its fail-closed
  path, and returns an error string instead of raising.
- A `Kit` with a `rate_limiter` did not pace `stream_consensus` or
  `stream_react_loop`. Both now take one token per call, like every other
  pattern.
- `AnthropicBatchClient` HTTP error messages now pass through credential
  redaction, and its `base_url` and `results_url` checks reject a bare `http`
  or `https` with no host.
- A pattern that failed after billed LLM calls could report zero cost, so
  `Kit.usage` undercounted. `ProviderError`, `RateLimitError`, `PermanentError`,
  `ConsensusFailedError` and other `ExecutionKitError`s raised from a pattern or
  a message-batch helper now carry the usage recorded before the failure.
- `Workflow.run` and `Plan.execute` now add the usage of completed steps to the
  error from a failing step, as `pipe` does.
- The `ExceptionGroup` from mixed failures in `consensus` or `map_reduce` now
  carries the recorded usage in a `cost` attribute, so `Kit.usage` and `pipe` no
  longer lose it.
- `extract_json` raised `RecursionError` instead of `ValueError` on deeply
  nested input (a few thousand unclosed or closed `[`/`{` levels, e.g. from a
  runaway model response). It now raises `ValueError` like every other
  unparseable input.
- `consensus` and `map_reduce` raised an `ExceptionGroup` instead of the
  documented error when more than one sample failed the same way at once (for
  example several samples exceeding `max_cost`), so
  `except BudgetExhaustedError` missed it. They now raise that error, with the
  group as `__cause__`.
- `consensus`, `map_reduce` and `Workflow.run` now raise `BudgetExhaustedError`
  whenever any of the failures in a concurrent batch is a budget error, even
  when a sibling task failed for another reason in the same instant, and
  `Workflow.run` also raises the shared type when several parallel steps fail
  alike. The group stays as `__cause__`. Only failures that are all different
  and include no budget error still surface as an `ExceptionGroup`, so
  `except*` is no longer needed to catch running out of budget.

### Changed

- The provider contract (`ToolCall`, `LLMResponse`, `LLMProvider`,
  `ToolCallingProvider`, `StreamingProvider`) now lives in
  `executionkit.protocols`, and credential redaction in
  `executionkit._redaction`. Every old import from `executionkit.provider`
  still works and yields the same object; only the classes' `__module__`
  changes.
- Dev-only: `hypothesis` added to the `dev` extra and `requirements.lock`;
  property tests for JSON extraction and vote tallying
  (`tests/engine/test_properties.py`). The runtime package remains
  dependency-free.

## [0.4.0] - 2026-09-23

### Added

- `ClaudeAgentProvider` (`executionkit/claude_sdk.py`, `[claude]` extra) — a third
  transport that reaches Claude through `claude-agent-sdk` and a **Claude
  subscription sign-in** rather than an API key, making the patterns usable to
  operators who pay for a subscription instead of API credits. Satisfies
  `LLMProvider` and `StreamingProvider`, so it drops into `consensus()`,
  `refine_loop()`, `map_reduce()`, `structured()`, `pipe()`, and `Kit`
  unchanged. The base install stays dependency-free (ADR-004 is not superseded);
  the extra additionally requires the Claude Code CLI on `PATH`, which pip
  cannot express, and a missing CLI surfaces as `PermanentError` with that
  instruction. Three deliberate gaps, surfaced rather than emulated: the Agent
  SDK has no sampling temperature and no output-token ceiling, so `temperature`
  and `max_tokens` **warn** (use `effort` and `max_budget_usd`), and OpenAI tool
  schemas raise `PermanentError`. Because the class does not set
  `supports_tools`, `react_loop()` rejects it up front rather than failing
  mid-loop — and `consensus()` over this transport is weaker evidence than over
  `Provider`, since its sample diversity normally comes from temperature.
  The CLI subprocess has `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` blanked:
  the SDK spawns it with `{**os.environ, **options.env}`, so a process holding
  a key (any process using `AnthropicBatchClient`) would otherwise hand the
  child that key and silently bill the API account instead of the subscription,
  failing outright when the key is unfunded. Pass `env=` to restore API-key
  auth deliberately. See ADR-016.

### Changed

- MCP server: advance `PROTOCOL_VERSION` from `2025-06-18` to `2025-11-25`,
  the newest revision that still uses the `initialize`/`notifications/initialized`
  handshake this server implements, and add `2025-06-18` to
  `SUPPORTED_PROTOCOL_VERSIONS` so peers already negotiating that version keep
  working. Deliberately stops short of `2026-07-28`, which removes the
  handshake entirely in favor of per-request `_meta` versioning and a
  `server/discover` RPC — advertising that revision from inside an
  `initialize` frame would claim a wire contract this server does not speak.
  A `2026-07-28` client still degrades correctly against this server.
- Rewrite the maintained documentation around the current v0.3 API, including
  complete API navigation, execution and evaluation guides, provider examples,
  integration boundaries, recipes, architecture, and concise decision records.
  Documentation checks now compare the public exports, source modules, tracked
  pages, and pattern surfaces with the repository.
- `RetryConfig.max_retries` now means "retries **after** the initial call", so `with_retry()` makes up to `1 + max_retries` attempts instead of capping total attempts at `max_retries` **(behavior change)**. This makes the field agree with `structured()`'s own `max_retries`, which has always run `1 + max_retries` attempts. Practically: an existing `RetryConfig(max_retries=3)` now dispatches up to 4 calls rather than 3 — one more call, one more unit of cost, and one more backoff sleep in the worst case for a request that keeps failing. To keep the old behavior exactly, decrement the value (`max_retries=N` → `max_retries=N-1`); `max_retries=0` is unchanged and still means a single attempt with no retries. A `max_cost` `llm_calls` ceiling still caps total dispatched attempts, so budget-capped callers never see an extra wire call — but where that ceiling equals the old attempt count, the call now ends in `BudgetExhaustedError` (a `PatternError`) instead of the provider's own `ProviderError`, so a caller catching only `ProviderError` should widen it
- `RetryConfig` now raises `ValueError` when `max_retries` is negative, matching `structured()`. Previously a negative value made zero attempts and raised `RuntimeError("unreachable")` from inside `with_retry`

### Fixed

- `Workflow.run()` now raises `ValueError` when an `initial_context` key collides with a step name, instead of silently returning the caller's seed as that step's output without ever running it. Step completion is now tracked in a set independent from `outputs` membership, which previously doubled as both "seeded by initial_context" and "already executed" **(behavior change)**
- `react_loop()` now raises `ValueError` naming every collision, before the first provider call, when two or more `Tool` objects share a name. The registry was previously a last-write-wins dict comprehension, so tool calls (resolved by name alone) could only ever reach the last-registered handler — the earlier tool's schema was still sent to the model, but the tool itself was silently unreachable. Callers whose tool names were already unique see no behavior change **(behavior change)**
- Anthropic Message Batches results with a duplicate `custom_id` now raise `ProviderError` naming the id, instead of silently keeping the last-seen entry and dropping the rest. Unreachable with a conformant Batches file, but a contract violation should fail loudly rather than silently drop a sample
- Add streaming test coverage for the httpx SSE transport (`Provider._stream_httpx`) via `httpx.MockTransport` — a successful end-to-end stream plus 429/5xx and transport-error paths — closing a CI blind spot on the provider's default active transport (httpx is always installed as a `dev` extra, so this was previously untested, "green" code)
- Correct the `map_reduce()` docstring: `reduce_calls` is always `1` (the reduce call always runs, even for empty `inputs`; the prior "0 when empty" clause contradicted the implementation), and `total_calls` now documents the retry caveat — `map_count + 1` only when no attempt was retried, matching the `llm_calls` accounting already documented in the README
- CI now actually installs and exercises the `jsonschema` and `otel` extras. A stale lock file meant the four Tier-B JSON-Schema tool-argument validation tests had been import-skipping in every required job since `jsonschema` entered the `dev` extra (2026-06-16 lock vs. 2026-06-18 extra change), and no workflow at any trigger installed `otel` at all, so the four OTel span-attribute tests skipped everywhere and the README's OTel claims rested on undated local testing. `scripts/check_lock_parity.py` now fails CI on the same drift instead of letting it disarm tests silently, and a dedicated observability job asserts the SDK imports before running pytest. No runtime behavior changed; this restores test coverage on two already-shipped features that had gone dark

## [0.3.0] - 2026-07-08

### Added

- Add multi-turn conversation primitives. `react_loop` now accepts `messages=` (a prior conversation to continue, mutually exclusive with `prompt`) and returns the full updated transcript as `metadata["messages"]`, so callers can thread state across turns
- Add `Kit.turn(user_text, tools=...)` plus a `Kit.messages` transcript (and an optional `messages=` seed on `Kit`), giving a stateful conversational API on top of `react_loop`
- Add message-construction helpers `system_message`, `tool_message`, and `assistant_tool_calls_message` to `executionkit.engine.messages`
- Add `examples/conversational_assistant.py` demonstrating multi-turn tool use with context carryover
- Add a multi-turn eval harness — `ConversationScript`, `Turn`, and `run_conversation_script(script, kit)` — that drives a scripted conversation through a single `Kit` (state carries across turns) and returns an `EvalReport`, one result per turn
- Add optional rate limiting to `Kit` via a `rate_limiter: TokenBucket | None` parameter; a token is acquired before every pattern dispatch
- Add an optional `summarizer=` hook to `react_loop` that compresses history dropped by `max_history_messages` trimming into a system note for the active window (the stored transcript is unchanged); a `summarized` count is reported in metadata
- `react_loop` checkpoint state now includes the running `messages` transcript, enabling conversation-level resume
- Add a "Building a conversational assistant" recipe (`docs/recipes/assistant.md`) covering stateful turns, `structured()` intent/slot NLU, the streaming limitation, and `ConversationScript` evals
- Add the `map_reduce()` pattern — parallel fan-out over a collection of inputs, each processed independently, then reduced to a single answer (ADR-011)
- Add a stdlib-only MCP server — `python -m executionkit.mcp` speaks newline-delimited JSON-RPC 2.0 over stdio and exposes `consensus` and a demo-toolset-restricted `react_loop` as MCP tools (ADR-012)
- Add Anthropic Message Batches fan-out — `consensus_batch()` and `map_batch()` submit samples as a single batch job over a stdlib `urllib` client and score with the same `tally_votes` as the live `consensus()` pattern (ADR-014)

### Changed

- `react_loop()` no longer silently swallows unknown keyword arguments (the `**_` sink was removed); an unsupported kwarg now raises `TypeError`. `prompt` is now optional (defaults to `None`) and `tools` defaults to `()` **(behavior change)**

## [0.2.0] - 2026-06-08

### Added

- Add lightweight orchestration primitives: `Router`/`RouteRule` for provider selection before a pattern call, `Workflow`/`Step` for dependency-ordered async fan-out, and `Plan`/`PlanStep` for ordered plan-then-act execution
- Add approval gates — `ApprovalGate`, `ApprovalRequest`, `ApprovalDecision`, and `ApprovalDeniedError` — that require human or policy approval before tool execution, workflow steps, or plan steps; wired into `react_loop` (a denial becomes a tool observation) and into `Workflow`/`Plan` (a denial aborts)
- Add observability hooks — `TraceEvent`, `TraceCallback`, and `emit_trace` — emitting structured sync-or-async events for LLM call start/end/error, tool calls, workflow steps, plan steps, and approvals; add a `trace=` parameter to `consensus`, `refine_loop`, `react_loop`, and `structured`
- Add an eval harness — `EvalCase`, `EvalResult`, `EvalReport`, and `run_eval_suite()` for deterministic golden checks, plus `live_provider_from_env()` for opt-in live evals gated on `EXECUTIONKIT_LIVE_EVAL`; `EvalReport` reports `accuracy` and `summary()`
- Add an output-correctness eval suite: deterministic per-pattern golden datasets and a curated model-failure corpus that run offline in CI under a dedicated "Eval suite" gate, plus opt-in judge-calibration and per-pattern live-provider regression tiers and a scheduled/manual `Live Eval` workflow that runs them against a local Ollama model
- Add an `approval_gate=` parameter to `react_loop`, `Workflow.run`, and `Plan.execute`

### Changed

- Budget accounting now counts every dispatched wire attempt — including failed retries — toward `llm_calls`, and the dead `release_call()` slot-release path was removed; a `max_cost` `llm_calls` ceiling now caps total attempts, not just successes **(behavior change)**
- `Router.run(pattern, prompt, *, context=..., **kwargs)` takes routing inputs through an explicit `context` mapping disjoint from the pattern's keyword arguments, so a routing key (e.g. `tier`) can no longer leak into the pattern call and raise `TypeError`
- Broaden credential redaction to match common keyless token shapes (`ghp_`/`gho_`, `AIza`, `xox[bpoa]-`, `gsk_`, and `key=`/`token:`/`bearer …` variants) and apply it to transport-failure messages and malformed tool-argument echoes as well as HTTP error bodies

### Security

- Harden the `refine_loop` default judge: embedded `</response_to_rate>` envelope tags are stripped from candidate text so adversarial content cannot break out of the scoring sandbox
- Bounds-check provider-reported token usage (`_usage_int`): reject booleans, negatives, and absurdly large counts as `ProviderError` so a hostile or buggy endpoint cannot under-count and bypass `max_cost`
- Add `ApprovalGate` as an opt-in control for human/policy review before tool, workflow, or plan side effects

### Fixed

- Map urllib read-phase `TimeoutError` to a retryable `ProviderError` on the default (no-`httpx`) transport path, matching the `httpx` backend
- `Kit.usage` now records the partial cost carried by a raised `ExecutionKitError` (e.g. `BudgetExhaustedError`, `MaxIterationsError`) instead of dropping it when a pattern aborts
- Harden `Router.run` against a `prompt` key in the routing context colliding with the positional `prompt` argument to `select()`
- Strengthen ReAct history-trimming tests (remove `asyncio.coroutine`, unavailable since Python 3.11) and assert on `rounds`/`tool_calls_made`/`truncated_observations`/`messages_trimmed` metadata

## [0.1.0] - 2026-05-22

### Security

- Fix prompt injection in `refine_loop` default evaluator via XML delimiter sandboxing and input truncation to 32 768 chars
- Mask API key in `Provider.__repr__` — previously leaked `sk-...` values in logs and tracebacks
- Redact credential-pattern substrings from HTTP error messages using `_redact_sensitive` regex
- Return only exception type name (not message) from tool error handler in `react_loop` to prevent leaking internal details to the LLM
- Add Bandit SAST job to CI and Dependabot weekly auto-update configuration for pip and GitHub Actions

### Added

- Add the `structured()` pattern and `structured_sync()` wrapper for JSON extraction, optional validation, and repair retries
- Add optional `httpx` backend for HTTP connection pooling — install with `pip install executionkit[httpx]`; falls back to `urllib` when `httpx` is absent
- Add `max_history_messages: int | None` parameter to `react_loop` for capping message history size; always preserves the original user prompt
- Add `_validate_tool_args` helper in `react_loop` that validates tool call arguments against JSON Schema (required fields, `additionalProperties`, and type checks) before execution — uses stdlib only, no `jsonschema` dependency
- Add `aclose()` and async context manager support (`__aenter__`/`__aexit__`) to `Provider` for explicit HTTP client lifecycle management
- Add `messages_trimmed` counter to `react_loop` metadata
- Add MkDocs Material documentation site with public guides for installation, provider setup, patterns, recipes, API reference, contributing, license, and changelog
- Add architecture decision records for structural protocols, flat package layout, and single OpenAI-compatible provider design
- Add GitHub Pages documentation deployment workflow and CodeQL analysis workflow
- Add supply-chain hardening with `requirements.lock` and SBOM artifact generation in the publish workflow

### Fixed

- Fix `consensus` voting incorrectly splitting semantically identical responses that differ only in trailing newlines or internal whitespace — votes now use normalized text while the original winning response is preserved
- Fix `_parse_score` silently accepting scores outside the 0–10 range; now raises `ValueError` for out-of-range values
- Remove phantom `pydantic>=2.0` from `project.dependencies`; pydantic was never imported in the library source
- Fix strict MkDocs builds by excluding internal documents with stale cross-references from the public site

### Changed

- Change `PatternResult.metadata` type from `dict[str, Any]` to `MappingProxyType[str, Any]` to enforce true immutability on a frozen dataclass
- Update GitHub Actions workflow dependencies to current major versions
- Replace the old Astro documentation site with the MkDocs Material site
