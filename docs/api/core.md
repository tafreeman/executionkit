# Pattern API

This page renders signatures and docstrings straight from the source, so it matches
the code the site was built from. For when to use each function, read the task-focused
pages under [Patterns](../patterns/index.md).

## Async patterns

### `consensus`

::: executionkit.patterns.consensus.consensus

### `refine_loop`

::: executionkit.patterns.refine_loop.refine_loop

### `react_loop`

::: executionkit.patterns.react_loop.react_loop

### `structured`

::: executionkit.patterns.structured.structured

### `pipe`

::: executionkit.compose.pipe

### `map_reduce`

::: executionkit.patterns.map_reduce.map_reduce

## Synchronous wrappers

Each wrapper passes its arguments to its async counterpart and runs it with
`asyncio.run()`, which starts a new event loop. `react_loop_sync()` requires
`prompt`, so pass `None` when you continue a conversation with `messages`. Because
of `asyncio.run()`, a wrapper raises `RuntimeError` inside a running event loop,
such as a Jupyter cell or an async web handler, where you `await` the async pattern
instead.

::: executionkit.consensus_sync

::: executionkit.refine_loop_sync

::: executionkit.react_loop_sync

::: executionkit.structured_sync

::: executionkit.pipe_sync

::: executionkit.map_reduce_sync

## Results and values

::: executionkit.types.PatternResult

::: executionkit.types.StreamingPatternResult

::: executionkit.types.TokenUsage

::: executionkit.types.Tool

::: executionkit.types.RunContext

::: executionkit.types.tool

::: executionkit.types.VotingStrategy

::: executionkit.types.TerminationReason

`Evaluator` is the async callable that `refine_loop()` uses to score each draft.

```text
Callable[[str, LLMProvider], Awaitable[float]]
```

It must return a finite score in the inclusive range `[0.0, 1.0]`, because
`refine_loop()` feeds that score to its convergence check and raises
`ValueError` for NaN or any value outside the range.

`refine_loop()` and `react_loop()` call the `CheckpointCallback` you pass as
`on_checkpoint` with an iteration index and a plain state dictionary. It may be
synchronous or async.

```text
Callable[[int, dict[str, Any]], Awaitable[None] | None]
```

`PatternStep` is the callable protocol that `pipe()` accepts for each step, and
`pipe()` passes each step's output to the next step as its `prompt`.

```text
async def step(
    provider: LLMProvider,
    prompt: str,
    **kwargs: Any,
) -> PatternResult[Any]:
    ...
```

## Advanced helpers

Most applications should call a pattern or `Kit` directly. A custom pattern can use
these helpers to get the same completion, budget enforcement, retry and tracing path
that the built-in patterns use.

::: executionkit.patterns.base.checked_complete

::: executionkit.patterns.base.checked_stream

::: executionkit.patterns.base.validate_score

::: executionkit.engine.json_extraction.extract_json

`checked_complete()` and `checked_stream()` require a caller-owned `CostTracker`.
Each one checks the budget and reserves a call slot with no `await` in between, so
concurrent asyncio tasks sharing one tracker cannot both claim the final slot. If
you change these helpers or write your own budget check, keep that interval free
of `await`.
