"""Golden and live eval tests for ExecutionKit."""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import pytest

from executionkit._mock import MockProvider
from executionkit.provider import LLMResponse, Provider, ToolCall
from executionkit.types import PatternResult, Tool


async def test_run_eval_suite_reports_pass_and_failure() -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    report = await run_eval_suite(
        [
            EvalCase(
                name="passing",
                run=lambda: "ok",
                check=lambda value: value == "ok",
            ),
            EvalCase(
                name="failing",
                run=lambda: "bad",
                check=lambda value: "expected ok" if value != "ok" else None,
            ),
        ]
    )

    assert report.passed is False
    assert report.total == 2
    assert report.passed_count == 1
    assert report.failed_count == 1
    assert report.failures[0].name == "failing"
    assert report.failures[0].reason == "expected ok"


async def test_deterministic_pattern_goldens_pass() -> None:
    from executionkit.evals import EvalCase, run_eval_suite
    from executionkit.patterns.consensus import consensus
    from executionkit.patterns.react_loop import react_loop
    from executionkit.patterns.refine_loop import refine_loop
    from executionkit.patterns.structured import structured

    async def consensus_golden() -> PatternResult[str]:
        return await consensus(
            MockProvider(responses=["alpha", "alpha", "beta"]),
            "choose",
            num_samples=3,
        )

    async def structured_golden() -> PatternResult[Any]:
        return await structured(
            MockProvider(responses=['{"answer": 42}']),
            "return json",
        )

    async def refine_golden() -> PatternResult[str]:
        scores = {"draft": 0.4, "better": 0.9}

        async def evaluator(value: str, provider: object) -> float:
            return scores[value]

        return await refine_loop(
            MockProvider(responses=["draft", "better"]),
            "improve",
            evaluator=evaluator,
            target_score=0.9,
            max_iterations=2,
        )

    async def react_golden() -> PatternResult[str]:
        async def execute_search(query: str) -> str:
            return f"found:{query}"

        tool = Tool(
            name="search",
            description="search",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
            execute=execute_search,
        )
        tool_call = LLMResponse(
            content="",
            tool_calls=(ToolCall("tc1", "search", {"query": "x"}),),
        )
        final = LLMResponse(content="done")
        return await react_loop(
            MockProvider(responses=[tool_call, final]), "find", [tool]
        )

    report = await run_eval_suite(
        [
            EvalCase(
                name="consensus-majority",
                run=consensus_golden,
                check=lambda result: (
                    result.value == "alpha"
                    and result.metadata["agreement_ratio"] == pytest.approx(2 / 3)
                ),
            ),
            EvalCase(
                name="structured-json",
                run=structured_golden,
                check=lambda result: result.value == {"answer": 42},
            ),
            EvalCase(
                name="refine-best",
                run=refine_golden,
                check=lambda result: (
                    result.value == "better" and result.score == pytest.approx(0.9)
                ),
            ),
            EvalCase(
                name="react-tool",
                run=react_golden,
                check=lambda result: (
                    result.value == "done" and result.metadata["tool_calls_made"] == 1
                ),
            ),
        ]
    )

    assert report.passed is True
    assert report.failed_count == 0


def test_live_provider_from_env_returns_none_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from executionkit.evals import live_provider_from_env

    monkeypatch.delenv("EXECUTIONKIT_LIVE_EVAL", raising=False)

    assert live_provider_from_env() is None


def test_live_provider_from_env_requires_endpoint_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from executionkit.evals import live_provider_from_env

    monkeypatch.setenv("EXECUTIONKIT_LIVE_EVAL", "1")
    monkeypatch.delenv("EXECUTIONKIT_BASE_URL", raising=False)
    monkeypatch.delenv("EXECUTIONKIT_MODEL", raising=False)

    with pytest.raises(ValueError, match="EXECUTIONKIT_BASE_URL"):
        live_provider_from_env()


def test_live_provider_from_env_builds_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from executionkit.evals import live_provider_from_env

    monkeypatch.setenv("EXECUTIONKIT_LIVE_EVAL", "1")
    monkeypatch.setenv("EXECUTIONKIT_BASE_URL", "http://localhost:11434/v1")
    monkeypatch.setenv("EXECUTIONKIT_MODEL", "llama3.2")
    monkeypatch.setenv("EXECUTIONKIT_API_KEY", "local")

    provider = live_provider_from_env()

    assert isinstance(provider, Provider)
    assert provider.base_url == "http://localhost:11434/v1"
    assert provider.model == "llama3.2"


async def test_live_eval_min_accuracy_constant_is_defined() -> None:
    """LIVE_EVAL_MIN_ACCURACY must be a float in (0, 1] so it is usable as a
    meaningful accuracy gate for non-deterministic suites."""
    from executionkit.evals import LIVE_EVAL_MIN_ACCURACY

    assert isinstance(LIVE_EVAL_MIN_ACCURACY, float)
    assert 0.0 < LIVE_EVAL_MIN_ACCURACY <= 1.0


async def test_run_eval_suite_live_tier_passes_on_partial_accuracy() -> None:
    """A suite with one tolerated failure still passes when accuracy >= threshold.

    This validates the live-tier gating path: report.accuracy_passed is True
    even though report.passed is False, as long as accuracy >= min_accuracy.
    """
    from executionkit.evals import LIVE_EVAL_MIN_ACCURACY, EvalCase, run_eval_suite

    # 9 pass, 1 fail → accuracy = 0.9 which should be >= LIVE_EVAL_MIN_ACCURACY (0.9).
    passing_case = EvalCase(name="ok", run=lambda: "ok", check=lambda v: v == "ok")
    failing_case = EvalCase(
        name="flaky", run=lambda: "wrong", check=lambda v: v == "ok"
    )
    cases = [passing_case] * 9 + [failing_case]

    report = await run_eval_suite(cases, min_accuracy=LIVE_EVAL_MIN_ACCURACY)

    # The suite has one failure — the strict all-or-nothing gate would reject it.
    assert report.passed is False
    # But the accuracy gate approves it.
    assert report.accuracy_passed is True
    assert report.accuracy >= LIVE_EVAL_MIN_ACCURACY


async def test_run_eval_suite_live_tier_fails_below_threshold() -> None:
    """Accuracy below min_accuracy must make accuracy_passed return False."""
    from executionkit.evals import EvalCase, run_eval_suite

    passing_case = EvalCase(name="ok", run=lambda: "ok", check=lambda v: v == "ok")
    failing_case = EvalCase(name="bad", run=lambda: "wrong", check=lambda v: v == "ok")
    # 1 pass, 1 fail → accuracy = 0.5 which is below 0.9
    report = await run_eval_suite([passing_case, failing_case], min_accuracy=0.9)

    assert report.accuracy_passed is False


async def test_run_eval_suite_deterministic_requires_all_passed() -> None:
    """Without min_accuracy, accuracy_passed falls back to passed (100%)."""
    from executionkit.evals import EvalCase, run_eval_suite

    passing_case = EvalCase(name="ok", run=lambda: "ok", check=lambda v: v == "ok")
    failing_case = EvalCase(name="bad", run=lambda: "wrong", check=lambda v: v == "ok")
    report = await run_eval_suite([passing_case, failing_case])

    # No min_accuracy set — accuracy_passed mirrors passed.
    assert report.accuracy_passed is report.passed
    assert report.accuracy_passed is False


async def test_run_eval_suite_empty_cases() -> None:
    from executionkit.evals import run_eval_suite

    report = await run_eval_suite([])

    assert report.results == ()
    assert report.total == 0
    assert report.passed is True


async def test_run_eval_suite_bounds_concurrency() -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    active = 0
    peak = 0

    async def tracked_run() -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "ok"

    cases = [
        EvalCase(name=f"case-{i}", run=tracked_run, check=lambda v: v == "ok")
        for i in range(8)
    ]

    report = await run_eval_suite(cases, max_concurrency=3)

    assert report.passed is True
    assert report.total == 8
    assert peak == 3


async def test_run_eval_suite_max_concurrency_one_runs_sequentially() -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    events: list[str] = []

    def make_case(index: int) -> EvalCase:
        async def run() -> int:
            events.append(f"start-{index}")
            await asyncio.sleep(0.005)
            events.append(f"end-{index}")
            return index

        return EvalCase(
            name=f"seq-{index}",
            run=run,
            check=lambda v, expected=index: v == expected,
        )

    report = await run_eval_suite([make_case(i) for i in range(4)], max_concurrency=1)

    assert report.passed is True
    assert events == [
        "start-0",
        "end-0",
        "start-1",
        "end-1",
        "start-2",
        "end-2",
        "start-3",
        "end-3",
    ]


async def test_run_eval_suite_preserves_input_result_order() -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    delays = [0.05, 0.01, 0.03, 0.0]

    def make_case(index: int, delay: float) -> EvalCase:
        async def run() -> int:
            await asyncio.sleep(delay)
            return index

        return EvalCase(
            name=f"case-{index}",
            run=run,
            check=lambda v, expected=index: v == expected,
        )

    cases = [make_case(i, d) for i, d in enumerate(delays)]
    report = await run_eval_suite(cases, max_concurrency=4)

    assert report.passed is True
    assert [r.name for r in report.results] == [f"case-{i}" for i in range(len(delays))]


async def test_run_eval_suite_isolates_case_exceptions() -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    async def fail() -> str:
        await asyncio.sleep(0.01)
        raise RuntimeError("boom")

    async def succeed(value: str) -> str:
        await asyncio.sleep(0.01)
        return value

    report = await run_eval_suite(
        [
            EvalCase(name="first", run=lambda: succeed("a"), check=lambda v: v == "a"),
            EvalCase(name="broken", run=fail, check=lambda _: True),
            EvalCase(name="last", run=lambda: succeed("b"), check=lambda v: v == "b"),
        ],
        max_concurrency=3,
    )

    assert report.passed is False
    assert report.passed_count == 2
    assert report.failed_count == 1
    assert [r.name for r in report.results] == ["first", "broken", "last"]
    assert report.results[1].passed is False
    assert report.results[1].reason == "RuntimeError: boom"


class _CustomBaseSignal(BaseException):
    """Non-Exception BaseException for testing propagation through gather_resilient."""


@pytest.mark.parametrize(
    "exc_cls",
    [asyncio.CancelledError, _CustomBaseSignal],
)
async def test_run_eval_suite_propagates_base_exceptions(
    exc_cls: type[BaseException],
) -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    async def raise_signal() -> str:
        raise exc_cls("stop")

    cases = [
        EvalCase(name="ok", run=lambda: "ok", check=lambda v: v == "ok"),
        EvalCase(name="signal", run=raise_signal, check=lambda _: True),
    ]

    with pytest.raises(exc_cls):
        await run_eval_suite(cases, max_concurrency=2)


@pytest.mark.parametrize(
    "exc_instance",
    [KeyboardInterrupt("ctrl-c"), SystemExit(1)],
)
async def test_run_eval_suite_reraises_control_flow_signals_from_gather(
    monkeypatch: pytest.MonkeyPatch,
    exc_instance: BaseException,
) -> None:
    import executionkit.evals as evals_mod
    from executionkit.evals import EvalCase, run_eval_suite

    async def fake_gather_resilient(
        coros: list[Any], *, max_concurrency: int = 10
    ) -> list[Any]:
        for coro in coros:
            coro.close()
        return [exc_instance]

    monkeypatch.setattr(evals_mod, "gather_resilient", fake_gather_resilient)

    cases = [EvalCase(name="signal", run=lambda: "ok", check=lambda v: v == "ok")]

    with pytest.raises(type(exc_instance)):
        await run_eval_suite(cases, max_concurrency=1)


@pytest.mark.parametrize("bad_limit", [0, -1])
async def test_run_eval_suite_rejects_invalid_max_concurrency(bad_limit: int) -> None:
    from executionkit.evals import EvalCase, run_eval_suite

    cases = [EvalCase(name="ok", run=lambda: "ok", check=lambda v: v == "ok")]

    with pytest.raises(ValueError, match="max_concurrency must be >= 1"):
        await run_eval_suite(cases, max_concurrency=bad_limit)


async def test_run_eval_suite_concurrent_speedup_over_sequential() -> None:
    from executionkit._constants import DEFAULT_MAX_CONCURRENCY
    from executionkit.evals import EvalCase, run_eval_suite

    case_count = 6
    delay = 0.03

    def make_cases() -> list[EvalCase]:
        async def delayed() -> str:
            await asyncio.sleep(delay)
            return "ok"

        return [
            EvalCase(name=f"delayed-{i}", run=delayed, check=lambda v: v == "ok")
            for i in range(case_count)
        ]

    seq_start = time.perf_counter()
    seq_report = await run_eval_suite(make_cases(), max_concurrency=1)
    seq_elapsed = time.perf_counter() - seq_start

    par_start = time.perf_counter()
    par_report = await run_eval_suite(
        make_cases(), max_concurrency=DEFAULT_MAX_CONCURRENCY
    )
    par_elapsed = time.perf_counter() - par_start

    assert seq_report.passed is True
    assert par_report.passed is True
    assert seq_elapsed >= case_count * delay * 0.8
    assert par_elapsed < seq_elapsed * 0.5


@pytest.mark.skipif(
    os.getenv("EXECUTIONKIT_LIVE_EVAL") != "1",
    reason="set EXECUTIONKIT_LIVE_EVAL=1 to run live endpoint evals",
)
async def test_live_structured_endpoint_eval() -> None:
    from executionkit.evals import live_provider_from_env
    from executionkit.patterns.structured import structured

    provider = live_provider_from_env()
    if provider is None:
        pytest.skip("live eval disabled")

    result = await structured(
        provider,
        'Return only JSON with this exact shape: {"answer": 42}',
        max_retries=1,
        temperature=0.0,
        max_tokens=64,
    )

    assert result.value == {"answer": 42}
