# Evaluation

The evaluation helpers run a function, check its result, and return structured
pass/fail data that your tests can inspect. They do not choose datasets, define
product quality, or make model results repeatable.

## Run repeatable cases

The following suite runs one deterministic case against a `MockProvider`, so it
needs no network access and gives the same result on every run.

```python
from executionkit import EvalCase, MockProvider, consensus, run_eval_suite


async def run_case() -> str:
    provider = MockProvider(responses=["FR", "FR", "DE"])
    result = await consensus(
        provider,
        "Return only the ISO country code for France.",
        num_samples=3,
    )
    return result.value


def check_case(value: str) -> str | None:
    return None if value == "FR" else f"expected FR, got {value!r}"


report = await run_eval_suite(
    [EvalCase(name="country_code", run=run_case, check=check_case)]
)

print(report.summary())
assert report.passed
```

`run` may be sync or async, but `check` must be a plain function, because the suite
does not await it and an async `check` always fails its case. The return value of
`check` decides the outcome:

| Return value | Outcome |
|---|---|
| `None`, `True`, or `""` | Pass |
| `False` | Fail with a generic reason |
| Non-empty string | Fail with that string as the reason |

An exception raised in `run` or `check` produces a failed `EvalResult`, and the
remaining cases still run. For repeatable cases, use `MockProvider` or pure
functions, and require that `report.passed` is true.

## Use an accuracy threshold

Live model output can vary between runs, so you can accept a partial pass rate with
`min_accuracy`. Set it only when that rate is an intentional part of the evaluation
definition:

```python
report = await run_eval_suite(cases, min_accuracy=0.8)

if not report.accuracy_passed:
    for failure in report.failures:
        print(failure.name, failure.reason)
```

With a threshold configured, `report.passed` still means that every case passed,
while `report.accuracy_passed` compares the measured accuracy with
`min_accuracy`.

Do not lower a threshold only to make an unstable run pass. Record the model,
endpoint, prompt version, dataset version, and sample size outside the basic
`EvalReport` when those values matter.

## Evaluate conversation state

Some defects only appear when a later answer depends on an earlier turn.
`ConversationScript` tests for them by driving several text-only turns through one
`Kit` and checking each reply:

```python
from executionkit import (
    ConversationScript,
    Kit,
    MockProvider,
    Turn,
    run_conversation_script,
)


def mentions_order(result) -> str | None:
    return None if "12345" in result.value else "order id missing"


script = ConversationScript(
    name="order_context",
    turns=(
        Turn("Remember order 12345.", mentions_order),
        Turn("Which order did I mention?", mentions_order),
    ),
)

kit = Kit(MockProvider(responses=["Order 12345 noted.", "You mentioned 12345."]))
report = await run_conversation_script(script, kit)
```

This helper calls `kit.turn()` without a tool list. Use a normal `EvalCase`
instead when the conversation must register tools or inspect application state
around each turn.

## Enable a live provider

`live_provider_from_env()` lets the same test suite include live checks without
calling a real endpoint unless you opt in:

```python
from executionkit import live_provider_from_env

provider = live_provider_from_env()
if provider is None:
    print("live eval disabled")
```

Enable it by setting these environment variables:

```text
EXECUTIONKIT_LIVE_EVAL=1
EXECUTIONKIT_BASE_URL=<OpenAI-compatible base URL>
EXECUTIONKIT_MODEL=<model ID>
EXECUTIONKIT_API_KEY=<optional key>
```

When the enable flag is absent, the helper returns `None`, and when the flag is set,
a missing base URL or model value raises `ValueError`.

Keep live checks separate from the required repeatable checks. A live run can
fail because of endpoint outages, rate limits, model changes, or sampling
variation, even when the package behavior is unchanged.

## Repository eval tiers

ExecutionKit's own tests are split into tiers, because each one answers a different
question:

| Tier | Question | Required for normal CI |
|---|---|---|
| Unit and golden cases | Does package code return the expected values and metadata for fixed inputs? | Yes |
| Failure corpus | Does package code handle named malformed or hostile inputs as specified? | Yes |
| Live provider | Can the package run against a configured real endpoint, and what outputs does that endpoint produce? | No |
| Judge calibration | Does the chosen judge rank controlled good and bad answers in the expected order? | No |
| Claude corpus review | Does an external model agree with the written expected outcome for each failure case? | No |

Only the first two tiers are repeatable package gates, while the live and judge
tiers provide additional evidence that is not proof of general model quality.

## Build useful cases

A good evaluation case states the behavior being checked, the input and relevant
configuration, and the expected result or failure mode. It also explains why the
check is stable and which change should make it fail. Prefer exact values, bounded
invariants, metadata, error types, or application rules, and avoid checks that only
assert that a non-empty string came back.

## Related

- [Evaluation API](../api/evaluation.md)
- [Conversational assistant recipe](../recipes/assistant.md)
- [ADR-006: failure corpus](../adr/006-eval-failure-corpus.md)
