"""Errors raised after billed LLM calls carry the usage spent before them."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any

import pytest

from executionkit import (
    Kit,
    MockProvider,
    Tool,
    consensus,
    map_reduce,
    pipe,
    react_loop,
    refine_loop,
    structured,
)
from executionkit.batches import consensus_batch, map_batch
from executionkit.engine.retry import RetryConfig
from executionkit.errors import (
    ConsensusFailedError,
    ExecutionKitError,
    ProviderError,
    RateLimitError,
)
from executionkit.planning import Plan, PlanStep
from executionkit.provider import LLMResponse, ToolCall
from executionkit.types import PatternResult, TokenUsage
from executionkit.workflow import Step, Workflow, WorkflowCheckpoint

NO_RETRY = RetryConfig(max_retries=0)
MAP = "map {item}"
REDUCE = "reduce {mapped_outputs}"


def _billed(content: str = "ok", **extra: Any) -> LLMResponse:
    return LLMResponse(
        content=content, usage={"input_tokens": 10, "output_tokens": 5}, **extra
    )


def _usage(billed: int, calls: int | None = None) -> TokenUsage:
    return TokenUsage(
        input_tokens=10 * billed,
        output_tokens=5 * billed,
        llm_calls=billed if calls is None else calls,
    )


class ScriptedProvider(MockProvider):
    """Returns responses in order and raises any exception found in the list."""

    def __init__(self, *script: LLMResponse | Exception) -> None:
        super().__init__()
        self._script = list(script)

    async def complete(self, messages: Any, **kwargs: Any) -> LLMResponse:
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _tool() -> Tool:
    async def execute() -> str:
        return "done"

    return Tool("noop", "noop", {"type": "object", "properties": {}}, execute)


def _tool_turn() -> LLMResponse:
    return _billed("", tool_calls=[ToolCall(id="1", name="noop", arguments={})])


async def test_unanimous_consensus_failure_reports_every_sample() -> None:
    kit = Kit(ScriptedProvider(_billed("a"), _billed("b"), _billed("c")))

    with pytest.raises(ConsensusFailedError) as info:
        await kit.consensus("q", num_samples=3, strategy="unanimous")

    assert info.value.cost == _usage(3)
    assert kit.usage == _usage(3)


@pytest.mark.parametrize("error_type", [ProviderError, RateLimitError])
async def test_consensus_provider_failure_reports_completed_samples(
    error_type: type[ExecutionKitError],
) -> None:
    provider = ScriptedProvider(_billed(), _billed(), error_type("boom"))

    with pytest.raises(error_type) as info:
        await consensus(provider, "q", num_samples=3, max_concurrency=1, retry=NO_RETRY)

    assert info.value.cost == _usage(2, calls=3)


async def test_map_reduce_reduce_failure_reports_map_calls() -> None:
    kit = Kit(ScriptedProvider(_billed(), _billed(), ProviderError("boom")))

    with pytest.raises(ProviderError):
        await kit.map_reduce(
            ["x", "y"],
            map_prompt_template=MAP,
            reduce_prompt_template=REDUCE,
            retry=NO_RETRY,
        )

    assert kit.usage == _usage(2, calls=3)


async def test_map_reduce_map_failure_reports_completed_calls() -> None:
    provider = ScriptedProvider(_billed(), ProviderError("boom"))

    with pytest.raises(ProviderError) as info:
        await map_reduce(
            provider,
            ["x", "y"],
            map_prompt_template=MAP,
            reduce_prompt_template=REDUCE,
            max_concurrency=1,
            retry=NO_RETRY,
        )

    assert info.value.cost == _usage(1, calls=2)


async def test_react_loop_provider_failure_reports_earlier_rounds() -> None:
    kit = Kit(ScriptedProvider(_tool_turn(), RateLimitError("slow down")))

    with pytest.raises(RateLimitError):
        await kit.turn("q", tools=[_tool()], retry=NO_RETRY)

    assert kit.usage == _usage(1, calls=2)


async def test_refine_loop_provider_failure_reports_earlier_calls() -> None:
    provider = ScriptedProvider(_billed("draft"), _billed("5"), ProviderError("boom"))

    with pytest.raises(ProviderError) as info:
        await refine_loop(provider, "q", retry=NO_RETRY)

    assert info.value.cost == _usage(2, calls=3)


async def test_structured_provider_failure_reports_parse_attempt() -> None:
    provider = ScriptedProvider(_billed("not json"), ProviderError("boom"))

    with pytest.raises(ProviderError) as info:
        await structured(provider, "q", retry=NO_RETRY)

    assert info.value.cost == _usage(1, calls=2)


async def test_custom_evaluator_error_keeps_its_cost_and_adds_the_loops() -> None:
    async def evaluator(text: str, llm: Any) -> float:
        raise ConsensusFailedError("judges split", cost=_usage(3))

    with pytest.raises(ConsensusFailedError) as info:
        await refine_loop(
            ScriptedProvider(_billed()), "q", evaluator=evaluator, retry=NO_RETRY
        )

    assert info.value.cost == _usage(4)


async def test_summarizer_error_keeps_its_cost_and_adds_the_loops() -> None:
    async def summarizer(dropped: Any) -> str:
        raise ProviderError("boom", cost=_usage(1))

    provider = ScriptedProvider(_tool_turn(), _tool_turn())

    with pytest.raises(ProviderError) as info:
        await react_loop(
            provider,
            "q",
            [_tool()],
            max_history_messages=3,
            summarizer=summarizer,
            retry=NO_RETRY,
        )

    assert info.value.cost == _usage(3)


async def test_validator_error_reports_the_call() -> None:
    def validator(value: Any) -> str:
        raise ProviderError("remote validator down")

    with pytest.raises(ProviderError) as info:
        await structured(
            ScriptedProvider(_billed("{}")), "q", validator=validator, retry=NO_RETRY
        )

    assert info.value.cost == _usage(1)


async def test_pipe_accumulates_a_provider_failure_across_steps() -> None:
    provider = ScriptedProvider(_billed(), ProviderError("boom"))

    async def step(llm: Any, prompt: str, **kwargs: Any) -> Any:
        return await consensus(llm, prompt, num_samples=1, retry=NO_RETRY)

    with pytest.raises(ProviderError) as info:
        await pipe(provider, "q", step, step)

    assert info.value.cost == _usage(1, calls=2)


async def test_stream_failure_reports_the_dispatched_call() -> None:
    kit = Kit(MockProvider(exception=ProviderError("boom")))
    result = await kit.stream_consensus("q")

    with pytest.raises(ProviderError) as info:
        async for _ in result.text_stream:
            pass

    assert info.value.cost == TokenUsage(llm_calls=1)


class _BatchClient:
    """Stands in for AnthropicBatchClient after a batch has ended."""

    def __init__(self, texts: list[str | None]) -> None:
        self._texts = texts

    async def create_batch(self, requests: Any) -> dict[str, Any]:
        self._ids = [request["custom_id"] for request in requests]
        return {"id": "batch_1"}

    async def get_batch(self, batch_id: str) -> dict[str, Any]:
        return {"processing_status": "ended", "results_url": "u"}

    async def fetch_results(self, results_url: str) -> list[dict[str, Any]]:
        return [
            _batch_entry(custom_id, text)
            for custom_id, text in zip(self._ids, self._texts, strict=True)
        ]


def _batch_entry(custom_id: str, text: str | None) -> dict[str, Any]:
    """A succeeded entry, or an errored one when *text* is ``None``."""
    if text is None:
        return {"custom_id": custom_id, "result": {"type": "errored"}}
    message = {
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    return {
        "custom_id": custom_id,
        "result": {"type": "succeeded", "message": message},
    }


async def test_batch_consensus_failure_reports_batch_usage() -> None:
    with pytest.raises(ConsensusFailedError) as info:
        await consensus_batch(
            _BatchClient(["a", "b"]),  # type: ignore[arg-type]
            "m",
            "q",
            num_samples=2,
            strategy="unanimous",
        )

    assert info.value.cost == _usage(2)


async def test_batch_failed_entry_reports_the_succeeded_entries() -> None:
    with pytest.raises(ProviderError) as info:
        await map_batch(
            _BatchClient(["a", None]),  # type: ignore[arg-type]
            "m",
            ["x", "y"],
        )

    assert info.value.cost == _usage(1, calls=2)


# ---------------------------------------------------------------------------
# Mixed ExceptionGroups and composed runs
# ---------------------------------------------------------------------------


def _mixed_failure() -> ScriptedProvider:
    """One billed sample, then two concurrent failures of different types."""
    return ScriptedProvider(_billed(), ProviderError("boom"), RateLimitError("slow"))


async def _sample_three(llm: Any, prompt: str, **kwargs: Any) -> Any:
    return await consensus(llm, prompt, num_samples=3, retry=NO_RETRY)


def _paid(billed: int) -> Any:
    """A workflow/plan step that succeeds after *billed* calls."""

    def run(context: dict[str, Any]) -> PatternResult[str]:
        return PatternResult(value="ok", cost=_usage(billed))

    return run


def _failing(billed: int, error_type: type[Exception] = ProviderError) -> Any:
    """A workflow/plan step that fails after *billed* calls."""

    def run(context: dict[str, Any]) -> None:
        if issubclass(error_type, ExecutionKitError):
            raise error_type("boom", cost=_usage(billed))
        raise error_type("boom")

    return run


async def test_mixed_consensus_failure_keeps_usage() -> None:
    kit = Kit(_mixed_failure())

    with pytest.raises(ExceptionGroup) as info:
        await kit.consensus("q", num_samples=3, retry=NO_RETRY)

    assert vars(info.value)["cost"] == _usage(1, calls=3)
    assert kit.usage == _usage(1, calls=3)


async def test_mixed_map_failure_keeps_usage() -> None:
    kit = Kit(_mixed_failure())

    with pytest.raises(ExceptionGroup):
        await kit.map_reduce(
            ["x", "y", "z"],
            map_prompt_template=MAP,
            reduce_prompt_template=REDUCE,
            retry=NO_RETRY,
        )

    assert kit.usage == _usage(1, calls=3)


async def test_pipe_adds_earlier_steps_to_a_mixed_failure() -> None:
    kit = Kit(
        ScriptedProvider(
            _billed(),
            _billed(),
            _billed(),
            _billed(),
            ProviderError("boom"),
            RateLimitError("slow"),
        )
    )

    with pytest.raises(ExceptionGroup):
        await kit.pipe("q", _sample_three, _sample_three)

    assert kit.usage == _usage(4, calls=6)


async def test_callback_mixed_failure_adds_the_loops_usage() -> None:
    judges = _mixed_failure()

    async def evaluator(text: str, llm: Any) -> float:
        await _sample_three(judges, text)
        return 1.0

    kit = Kit(ScriptedProvider(_billed()))

    with pytest.raises(ExceptionGroup):
        await kit.refine("q", evaluator=evaluator, retry=NO_RETRY)

    assert kit.usage == _usage(2, calls=4)


async def test_workflow_failure_adds_earlier_steps() -> None:
    workflow = Workflow(
        [Step("a", _paid(2)), Step("b", _failing(1), depends_on=("a",))]
    )

    with pytest.raises(ProviderError) as info:
        await workflow.run()

    assert info.value.cost == _usage(3)


async def test_workflow_failure_adds_completed_steps_of_the_same_batch() -> None:
    workflow = Workflow([Step("a", _paid(2)), Step("b", _failing(1))])

    with pytest.raises(ProviderError) as info:
        await workflow.run()

    assert info.value.cost == _usage(3)


async def test_workflow_adds_every_failed_step_of_a_batch() -> None:
    workflow = Workflow([Step("a", _failing(1)), Step("b", _failing(2))])

    with pytest.raises(ProviderError) as info:
        await workflow.run()

    assert info.value.cost == _usage(3)


async def test_workflow_mixed_failure_carries_usage() -> None:
    workflow = Workflow(
        [
            Step("a", _paid(1)),
            Step("b", _failing(2), depends_on=("a",)),
            Step("c", _failing(0, ValueError), depends_on=("a",)),
        ]
    )

    with pytest.raises(ExceptionGroup) as info:
        await workflow.run()

    assert vars(info.value)["cost"] == _usage(3)


async def test_resumed_workflow_failure_includes_checkpoint_usage() -> None:
    checkpoint = WorkflowCheckpoint(
        step_index=1, outputs=MappingProxyType({"a": "ok"}), cost=_usage(2)
    )
    workflow = Workflow(
        [Step("a", _paid(2)), Step("b", _failing(1), depends_on=("a",))]
    )

    with pytest.raises(ProviderError) as info:
        await workflow.run(resume_from=checkpoint)

    assert info.value.cost == _usage(3)


async def test_workflow_unresolved_dependencies_report_completed_steps() -> None:
    workflow = Workflow([Step("a", _paid(2)), Step("b", _paid(1), depends_on=("b",))])

    with pytest.raises(ExecutionKitError) as info:
        await workflow.run()

    assert info.value.cost == _usage(2)


async def test_plan_failure_adds_earlier_steps_without_mutating_the_error() -> None:
    original = ProviderError("boom", cost=_usage(1))

    def fail(context: dict[str, Any]) -> None:
        raise original

    plan = Plan([PlanStep("a", "do a", _paid(2)), PlanStep("b", "do b", fail)])

    with pytest.raises(ProviderError) as info:
        await plan.execute()

    assert info.value.cost == _usage(3)
    assert original.cost == _usage(1)


async def test_plan_mixed_failure_adds_earlier_steps() -> None:
    llm = _mixed_failure()

    async def sample(context: dict[str, Any]) -> Any:
        return await _sample_three(llm, "q")

    plan = Plan([PlanStep("a", "do a", _paid(2)), PlanStep("b", "do b", sample)])

    with pytest.raises(ExceptionGroup) as info:
        await plan.execute()

    assert vars(info.value)["cost"] == _usage(3, calls=5)


class _QuotaError(ProviderError):
    """A caller's own error type with a required argument."""

    def __init__(self, message: str, *, limit: int) -> None:
        super().__init__(message, cost=_usage(1))
        self.limit = limit


@pytest.mark.parametrize("runner", ["workflow", "plan"])
async def test_custom_error_subclass_survives_cost_accumulation(runner: str) -> None:
    def fail(context: dict[str, Any]) -> None:
        raise _QuotaError("quota", limit=7)

    run = (
        Workflow([Step("a", _paid(2)), Step("b", fail, depends_on=("a",))]).run
        if runner == "workflow"
        else Plan(
            [PlanStep("a", "do a", _paid(2)), PlanStep("b", "do b", fail)]
        ).execute
    )

    with pytest.raises(_QuotaError) as info:
        await run()

    assert (str(info.value), info.value.limit) == ("quota", 7)
    assert info.value.cost == _usage(3)


class _RegionError(ProviderError):
    __slots__ = ("region",)


class _SlottedError(_RegionError):
    """A caller's error keeping state in slots, one of them never assigned."""

    __slots__ = ("limit", "unused")

    def __init__(self) -> None:
        super().__init__("quota", cost=_usage(1))
        self.region = "eu"
        self.limit = 7


@pytest.mark.parametrize("runner", ["pipe", "workflow", "plan"])
async def test_slotted_error_attributes_survive_cost_accumulation(runner: str) -> None:
    def fail(context: dict[str, Any]) -> None:
        raise _SlottedError

    async def paid_step(llm: Any, prompt: str, **kwargs: Any) -> Any:
        return _paid(2)({})

    async def failing_step(llm: Any, prompt: str, **kwargs: Any) -> Any:
        fail({})

    async def run() -> None:
        if runner == "pipe":
            await pipe(ScriptedProvider(), "q", paid_step, failing_step)
        elif runner == "workflow":
            await Workflow(
                [Step("a", _paid(2)), Step("b", fail, depends_on=("a",))]
            ).run()
        else:
            await Plan(
                [PlanStep("a", "do a", _paid(2)), PlanStep("b", "do b", fail)]
            ).execute()

    with pytest.raises(_SlottedError) as info:
        await run()

    assert (info.value.region, info.value.limit) == ("eu", 7)
    assert not hasattr(info.value, "unused")
    assert info.value.cost == _usage(3)


class _SlottedCostError(Exception):
    """Exception storing cost in a slot rather than its inherited __dict__."""

    __slots__ = ("cost", "detail")

    def __init__(self, message: str, detail: str = "x") -> None:
        super().__init__(message)
        self.detail = detail


class _SlottedDetailError(Exception):
    """Exception with a detail slot and an inherited __dict__ for cost."""

    __slots__ = ("detail",)

    def __init__(self, message: str, detail: str = "x") -> None:
        super().__init__(message)
        self.detail = detail


def test_set_error_cost_and_with_cost_on_slots_only_exceptions() -> None:
    from executionkit.errors import set_error_cost, with_cost

    err_with_slot = _SlottedCostError("boom", detail="d1")
    set_error_cost(err_with_slot, _usage(4))
    assert err_with_slot.cost == _usage(4)
    assert "cost" not in vars(err_with_slot)

    copied = with_cost(err_with_slot, _usage(7))
    assert isinstance(copied, _SlottedCostError)
    assert copied.detail == "d1"
    assert copied.cost == _usage(7)
    assert "cost" not in vars(copied)

    err_no_slot = _SlottedDetailError("boom", detail="d2")
    set_error_cost(err_no_slot, _usage(2))
    copied_no_slot = with_cost(err_no_slot, _usage(5))
    assert isinstance(copied_no_slot, _SlottedDetailError)
    assert copied_no_slot.detail == "d2"
    assert copied_no_slot.cost == _usage(5)
    assert err_no_slot.cost == _usage(2)
