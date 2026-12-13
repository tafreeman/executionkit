# Evaluation API

These types run repeatable checks, either as independent cases, each with its own
`run` and `check` functions, or as a scripted conversation, and report how many
passed.

## Single-run cases

::: executionkit.evals.EvalCase

::: executionkit.evals.EvalResult

::: executionkit.evals.EvalReport

::: executionkit.evals.run_eval_suite

## Conversation scripts

::: executionkit.evals.Turn

::: executionkit.evals.ConversationScript

::: executionkit.evals.run_conversation_script

## Live-provider helper

::: executionkit.evals.live_provider_from_env

`live_provider_from_env()` builds a provider only when you opt in, so a test suite
can include live checks without calling a real endpoint by default. It reads these
environment variables.

| Variable | Required when enabled |
|---|---|
| `EXECUTIONKIT_LIVE_EVAL=1` | Enables construction. |
| `EXECUTIONKIT_BASE_URL` | Yes |
| `EXECUTIONKIT_MODEL` | Yes |
| `EXECUTIONKIT_API_KEY` | No |

It returns `None` unless `EXECUTIONKIT_LIVE_EVAL=1`, and it raises `ValueError`
when the flag is set but a required value is missing. Read the
[Evaluation guide](../guides/evaluation.md) for examples and for the difference
between repeatable and live checks.
