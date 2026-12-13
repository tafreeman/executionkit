"""Errors raised after billed LLM calls carry the usage spent before them."""

from __future__ import annotations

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
from executionkit.provider import LLMResponse, ToolCall
from executionkit.types import TokenUsage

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
