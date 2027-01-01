"""Tests for structured streaming across stream_structured, structured(stream=True),
Kit.stream_structured, stream_react_loop, and StreamingPatternResult.structured_stream.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypedDict

import pytest

from executionkit import (
    DEFAULT_RETRY,
    ImagePart,
    Kit,
    MaxIterationsError,
    MockProvider,
    PatternError,
    RoundCompleteEvent,
    StreamingPatternResult,
    StructuredDeltaEvent,
    TerminationReason,
    TextDeltaEvent,
    TokenUsage,
    Tool,
    ToolCall,
    ToolCallEvent,
    ToolResultEvent,
    stream_react_loop,
    stream_structured,
    structured,
    structured_sync,
)
from executionkit.provider import LLMResponse

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@dataclass
class _WeatherReport:
    city: str
    temp_c: int


class _WeatherTD(TypedDict):
    city: str
    temp_c: int


class _DuckPydanticReport:
    """Minimal duck-typed Pydantic v2 model (zero pydantic dependency)."""

    def __init__(self, *, city: str, temp_c: int) -> None:
        self.city = city
        self.temp_c = temp_c

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, _DuckPydanticReport)
            and self.city == other.city
            and self.temp_c == other.temp_c
        )

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "temp_c": {"type": "integer"},
            },
            "required": ["city", "temp_c"],
            "additionalProperties": False,
        }

    @classmethod
    def model_validate(cls, data: Any) -> _DuckPydanticReport:
        if not isinstance(data, dict):
            raise ValueError("expected an object")
        if "city" not in data or not isinstance(data["city"], str):
            raise ValueError("city must be a string")
        if "temp_c" not in data or not isinstance(data["temp_c"], int):
            raise ValueError("temp_c must be an integer")
        return cls(city=data["city"], temp_c=data["temp_c"])


class _NonStreamingProvider:
    async def complete(self, messages: Any, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content='{"city": "Austin", "temp_c": 21}')


def _make_lookup_tool() -> Tool:
    async def _lookup(city: str) -> str:
        return f"{city}: 21C"

    return Tool(
        name="lookup_weather",
        description="Look up current temperature for a city",
        parameters={
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
        },
        execute=_lookup,
    )


# ---------------------------------------------------------------------------
# stream_structured & structured(stream=True)
# ---------------------------------------------------------------------------


class TestStreamStructured:
    async def test_dataclass_progressive_snapshots_and_hydration(self) -> None:
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content='{"city": "Austin", "temp_c": 21}',
                    usage=MappingProxyType(
                        {"prompt_tokens": 10, "completion_tokens": 7}
                    ),
                )
            ]
        )
        result = await stream_structured(provider, "Weather?", schema=_WeatherReport)
        events = [ev async for ev in result.structured_stream]

        partials = [ev for ev in events if not ev.is_final]
        finals = [ev for ev in events if ev.is_final]

        assert len(partials) >= 2
        assert all(ev.attempt == 1 and ev.round == 1 for ev in events)
        assert {"city": "Austin"} in [ev.value for ev in partials]
        # Consecutive partial snapshots are deduplicated
        for prev, curr in pairwise(partials):
            assert prev.value != curr.value

        assert len(finals) == 1
        assert isinstance(finals[0].value, _WeatherReport)
        assert finals[0].value == _WeatherReport(city="Austin", temp_c=21)
        assert result.metadata["validated"] is True
        assert result.metadata["schema_name"] == "_WeatherReport"
        assert result.metadata["response_format_sent"] is True
        assert result.cost == TokenUsage(input_tokens=10, output_tokens=7, llm_calls=1)
        assert provider.calls[0].kwargs["response_format"]["type"] == "json_schema"

    async def test_typeddict_duck_pydantic_and_raw_schema(self) -> None:
        raw_schema = {
            "type": "object",
            "properties": {"city": {"type": "string"}, "temp_c": {"type": "integer"}},
            "required": ["city", "temp_c"],
        }
        payload = '{"city": "Mobile", "temp_c": 24}'

        # TypedDict
        res_td = await stream_structured(
            MockProvider(responses=[payload]), "Weather?", schema=_WeatherTD
        )
        td_events = [ev async for ev in res_td.structured_stream]
        assert td_events[-1].is_final is True
        assert td_events[-1].value == {"city": "Mobile", "temp_c": 24}

        # Duck-typed Pydantic v2
        res_pyd = await stream_structured(
            MockProvider(responses=[payload]), "Weather?", schema=_DuckPydanticReport
        )
        pyd_events = [ev async for ev in res_pyd.structured_stream]
        assert pyd_events[-1].is_final is True
        assert isinstance(pyd_events[-1].value, _DuckPydanticReport)
        assert pyd_events[-1].value == _DuckPydanticReport(city="Mobile", temp_c=24)

        # Raw JSON Schema mapping
        res_raw = await stream_structured(
            MockProvider(responses=[payload]), "Weather?", schema=raw_schema
        )
        raw_events = [ev async for ev in res_raw.structured_stream]
        assert raw_events[-1].is_final is True
        assert raw_events[-1].value == {"city": "Mobile", "temp_c": 24}

    async def test_validator_runs_only_on_complete_payload_and_repairs(self) -> None:
        seen_values: list[Any] = []

        def _validator(report: _WeatherReport) -> str | None:
            seen_values.append(report)
            if report.temp_c < 0:
                return "temp_c must be non-negative"
            return None

        provider = MockProvider(
            responses=[
                LLMResponse(
                    content='{"city": "Austin", "temp_c": -5}',
                    usage=MappingProxyType(
                        {"prompt_tokens": 10, "completion_tokens": 5}
                    ),
                ),
                LLMResponse(
                    content='{"city": "Austin", "temp_c": 21}',
                    usage=MappingProxyType(
                        {"prompt_tokens": 15, "completion_tokens": 6}
                    ),
                ),
            ]
        )
        result = await structured(
            provider,
            "Weather?",
            schema=_WeatherReport,
            validator=_validator,
            max_retries=2,
            stream=True,
        )
        events = [ev async for ev in result.event_stream]

        # Validator called once per completed attempt, never on partials
        assert seen_values == [
            _WeatherReport(city="Austin", temp_c=-5),
            _WeatherReport(city="Austin", temp_c=21),
        ]

        struct_events = [ev for ev in events if isinstance(ev, StructuredDeltaEvent)]
        attempt_1 = [ev for ev in struct_events if ev.attempt == 1]
        attempt_2 = [ev for ev in struct_events if ev.attempt == 2]
        assert attempt_1 and all(not ev.is_final for ev in attempt_1)
        assert attempt_2 and attempt_2[-1].is_final is True
        assert attempt_2[-1].value == _WeatherReport(city="Austin", temp_c=21)

        completions = [ev for ev in events if isinstance(ev, RoundCompleteEvent)]
        assert len(completions) == 2
        assert completions[0].termination_reason is None
        assert completions[1].termination_reason is TerminationReason.NATURAL
        assert result.metadata["parse_attempts"] == 2
        assert result.metadata["repair_attempts"] == 1
        assert result.cost == TokenUsage(input_tokens=25, output_tokens=11, llm_calls=2)

    async def test_repair_exhaustion_raises_pattern_error_with_cost(self) -> None:
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="not json",
                    usage=MappingProxyType(
                        {"prompt_tokens": 4, "completion_tokens": 2}
                    ),
                ),
                LLMResponse(
                    content='{"city": "Austin"}',  # missing temp_c
                    usage=MappingProxyType(
                        {"prompt_tokens": 6, "completion_tokens": 3}
                    ),
                ),
            ]
        )
        result = await stream_structured(
            provider, "Weather?", schema=_WeatherReport, max_retries=1
        )
        with pytest.raises(PatternError, match="missing required field") as exc_info:
            async for _ in result.structured_stream:
                pass
        assert exc_info.value.cost == TokenUsage(
            input_tokens=10, output_tokens=5, llm_calls=2
        )
        assert result.cost == TokenUsage(input_tokens=10, output_tokens=5, llm_calls=2)

    async def test_repair_keeps_the_image_from_the_prompt(self) -> None:
        provider = MockProvider(
            responses=["not json", '{"city": "Austin", "temp_c": 21}']
        )
        image = ImagePart.from_bytes(b"png-bytes", media_type="image/png")
        result = await stream_structured(
            provider, ["Read the weather map.", image], schema=_WeatherReport
        )
        events = [event async for event in result.structured_stream]

        assert events[-1].value == _WeatherReport(city="Austin", temp_c=21)
        first, repair = (call.messages for call in provider.calls)
        assert repair[0] == first[0]
        assert "image_url" in str(repair[0])

    async def test_non_streaming_provider_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="StreamingProvider"):
            await stream_structured(_NonStreamingProvider(), "p")  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="StreamingProvider"):
            await structured(_NonStreamingProvider(), "p", stream=True)  # type: ignore[arg-type]

    async def test_structured_stream_true_warns_on_retry(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = MockProvider(responses=['{"a": 1}'])
        with caplog.at_level("WARNING"):
            result = await structured(provider, "p", retry=DEFAULT_RETRY, stream=True)
            events = [ev async for ev in result.structured_stream]
        assert events[-1].value == {"a": 1}
        assert any("retry is not supported" in r.getMessage() for r in caplog.records)

    def test_structured_sync_rejects_stream_true(self) -> None:
        with pytest.raises(ValueError, match="structured_sync"):
            structured_sync(MockProvider(responses=['{"a": 1}']), "p", stream=True)

    async def test_stream_structured_avoids_snapshot_key_and_json_dumps_in_chunk_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        import executionkit.engine.partial_json as pj

        def _forbid(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("must not serialize snapshots during streaming")

        monkeypatch.setattr(pj, "_snapshot_key", _forbid)
        monkeypatch.setattr(json, "dumps", _forbid)

        provider = MockProvider(
            responses=['{"city": "Austin", "temp_c": 21, "ok": true}']
        )
        result = await stream_structured(provider, "Weather?")
        partials: list[Any] = []
        async for ev in result.structured_stream:
            if not ev.is_final:
                # Mutate earlier yielded snapshot in-place to verify isolation
                if isinstance(ev.value, dict):
                    ev.value["mutated"] = True
                partials.append(ev.value)
            else:
                assert ev.value == {"city": "Austin", "temp_c": 21, "ok": True}

        assert len(partials) >= 3
        # Ensure mutation of earlier snapshots never leaked into the final partial
        last_partial = dict(partials[-1])
        last_partial.pop("mutated", None)
        assert last_partial == {"city": "Austin", "temp_c": 21, "ok": True}

    async def test_stream_react_loop_avoids_snapshot_key_and_deduplicates_int_vs_bool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import json

        import executionkit.engine.partial_json as pj

        def _forbid(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("must not serialize snapshots during streaming")

        monkeypatch.setattr(pj, "_snapshot_key", _forbid)
        monkeypatch.setattr(json, "dumps", _forbid)

        # Duplicate key transitioning 1 -> true exercises int vs bool deduplication
        provider = MockProvider(responses=['{"a": 1, "a": true}'])
        result = await stream_react_loop(
            provider,
            "Return json",
            schema={"type": "object", "properties": {"a": {"type": "boolean"}}},
        )
        events = [ev async for ev in result.structured_stream]
        partials = [ev.value for ev in events if not ev.is_final]
        assert any(
            isinstance(v, dict) and type(v.get("a")) is int and v["a"] == 1
            for v in partials
        )
        assert any(
            isinstance(v, dict) and type(v.get("a")) is bool and v["a"] is True
            for v in partials
        )
        assert events[-1].is_final is True
        assert events[-1].value == {"a": True}


# ---------------------------------------------------------------------------
# Kit.stream_structured & Kit.structured(stream=True)
# ---------------------------------------------------------------------------


class TestKitStreamStructured:
    async def test_kit_stream_structured_folds_usage_across_repairs(self) -> None:
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="bad",
                    usage=MappingProxyType(
                        {"prompt_tokens": 5, "completion_tokens": 2}
                    ),
                ),
                LLMResponse(
                    content='{"city": "Austin", "temp_c": 21}',
                    usage=MappingProxyType(
                        {"prompt_tokens": 9, "completion_tokens": 6}
                    ),
                ),
            ]
        )
        kit = Kit(provider)
        result = await kit.stream_structured(
            "Weather?", schema=_WeatherReport, max_retries=2
        )
        events = [ev async for ev in result.structured_stream]
        assert events[-1].is_final is True
        assert events[-1].value == _WeatherReport(city="Austin", temp_c=21)
        expected_usage = TokenUsage(input_tokens=14, output_tokens=8, llm_calls=2)
        assert result.cost == expected_usage
        assert kit.usage == expected_usage

    async def test_kit_structured_stream_true_delegates_and_folds(self) -> None:
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content='{"city": "Denver", "temp_c": 12}',
                    usage=MappingProxyType(
                        {"prompt_tokens": 7, "completion_tokens": 4}
                    ),
                )
            ]
        )
        kit = Kit(provider)
        result = await kit.structured("Weather?", schema=_WeatherReport, stream=True)
        assert isinstance(result, StreamingPatternResult)
        events = [ev async for ev in result.structured_stream]
        assert events[-1].value == _WeatherReport(city="Denver", temp_c=12)
        assert kit.usage == TokenUsage(input_tokens=7, output_tokens=4, llm_calls=1)

    async def test_kit_stream_structured_non_streaming_raises_type_error(self) -> None:
        kit = Kit(_NonStreamingProvider())  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="StreamingProvider"):
            await kit.stream_structured("Weather?")


# ---------------------------------------------------------------------------
# stream_react_loop & Kit.stream_react_loop with schema + validator
# ---------------------------------------------------------------------------


class TestStreamReactLoopStructured:
    async def test_tool_round_then_structured_streaming_with_repair(self) -> None:
        validator_calls: list[Any] = []

        def _validator(report: _WeatherReport) -> str | None:
            validator_calls.append(report)
            if report.temp_c == 0:
                return "temp_c cannot be zero"
            return None

        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="Checking weather...",
                    tool_calls=(
                        ToolCall(
                            id="tc1",
                            name="lookup_weather",
                            arguments={"city": "Austin"},
                        ),
                    ),
                    finish_reason="tool_calls",
                    usage=MappingProxyType(
                        {"prompt_tokens": 10, "completion_tokens": 5}
                    ),
                ),
                LLMResponse(
                    content='{"city": "Austin", "temp_c": 0}',
                    finish_reason="stop",
                    usage=MappingProxyType(
                        {"prompt_tokens": 14, "completion_tokens": 6}
                    ),
                ),
                LLMResponse(
                    content='{"city": "Austin", "temp_c": 21}',
                    finish_reason="stop",
                    usage=MappingProxyType(
                        {"prompt_tokens": 18, "completion_tokens": 6}
                    ),
                ),
            ]
        )

        kit = Kit(provider)
        result = await kit.stream_react_loop(
            "What is the weather in Austin?",
            [_make_lookup_tool()],
            schema=_WeatherReport,
            validator=_validator,
            max_output_retries=2,
        )
        events = [ev async for ev in result.event_stream]

        tool_calls = [ev for ev in events if isinstance(ev, ToolCallEvent)]
        tool_results = [ev for ev in events if isinstance(ev, ToolResultEvent)]
        struct_events = [ev for ev in events if isinstance(ev, StructuredDeltaEvent)]
        completions = [ev for ev in events if isinstance(ev, RoundCompleteEvent)]
        text_events = [ev for ev in events if isinstance(ev, TextDeltaEvent)]

        assert len(tool_calls) == 1
        assert len(tool_results) == 1
        assert tool_results[0].content == "Austin: 21C"
        assert text_events

        # Round 2 (attempt 1) failed validator; Round 3 (attempt 2) succeeded
        attempt_1 = [ev for ev in struct_events if ev.attempt == 1]
        attempt_2 = [ev for ev in struct_events if ev.attempt == 2]
        assert attempt_1 and all(not ev.is_final for ev in attempt_1)
        assert attempt_2 and attempt_2[-1].is_final is True
        assert attempt_2[-1].value == _WeatherReport(city="Austin", temp_c=21)
        assert attempt_2[-1].round == 3

        assert validator_calls == [
            _WeatherReport(city="Austin", temp_c=0),
            _WeatherReport(city="Austin", temp_c=21),
        ]

        assert len(completions) == 3
        assert completions[0].has_tool_calls is True
        assert completions[1].termination_reason is None
        assert completions[2].termination_reason is TerminationReason.NATURAL

        expected_usage = TokenUsage(input_tokens=42, output_tokens=17, llm_calls=3)
        assert result.cost == expected_usage
        assert kit.usage == expected_usage
        assert result.metadata["validated"] is True
        assert result.metadata["output_repair_attempts"] == 1
        assert result.metadata["schema_name"] == "_WeatherReport"
        assert result.metadata["response_format_sent"] is True

    async def test_stream_react_loop_output_retries_exhausted_raises_pattern_error(
        self,
    ) -> None:
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="not json",
                    usage=MappingProxyType(
                        {"prompt_tokens": 5, "completion_tokens": 2}
                    ),
                ),
                LLMResponse(
                    content="still not json",
                    usage=MappingProxyType(
                        {"prompt_tokens": 6, "completion_tokens": 3}
                    ),
                ),
            ]
        )
        result = await stream_react_loop(
            provider,
            "Return weather",
            schema=_WeatherReport,
            max_output_retries=1,
            max_rounds=5,
        )
        with pytest.raises(PatternError, match="JSON parse failed") as exc_info:
            async for _ in result.structured_stream:
                pass
        assert exc_info.value.cost == TokenUsage(
            input_tokens=11, output_tokens=5, llm_calls=2
        )

    async def test_stream_react_loop_max_rounds_hit_during_repair_raises_max_iterations(
        self,
    ) -> None:
        provider = MockProvider(responses=["not json", "still not json"])
        result = await stream_react_loop(
            provider,
            "Return weather",
            schema=_WeatherReport,
            max_output_retries=5,
            max_rounds=2,
        )
        with pytest.raises(MaxIterationsError):
            async for _ in result.structured_stream:
                pass


# ---------------------------------------------------------------------------
# Single-consumer guards across text_stream, event_stream, structured_stream
# ---------------------------------------------------------------------------


class TestSingleConsumerStructuredStream:
    @pytest.mark.parametrize(
        ("first_view", "second_view"),
        [
            ("structured_stream", "text_stream"),
            ("structured_stream", "event_stream"),
            ("text_stream", "structured_stream"),
            ("event_stream", "structured_stream"),
        ],
    )
    async def test_cannot_consume_two_views_on_event_backed_result(
        self, first_view: str, second_view: str
    ) -> None:
        provider = MockProvider(responses=['{"city": "Austin", "temp_c": 21}'])
        result = await stream_structured(provider, "Weather?", schema=_WeatherReport)
        first = getattr(result, first_view)
        second = getattr(result, second_view)

        await anext(first)
        with pytest.raises(RuntimeError, match="already been claimed"):
            await anext(second)
        await first.aclose()

    async def test_cannot_double_drain_structured_stream(self) -> None:
        provider = MockProvider(responses=['{"city": "Austin", "temp_c": 21}'])
        result = await stream_structured(provider, "Weather?", schema=_WeatherReport)
        events = [ev async for ev in result.structured_stream]
        assert events[-1].is_final is True
        with pytest.raises(RuntimeError, match="already been exhausted"):
            async for _ in result.structured_stream:
                pass

    async def test_text_backed_result_structured_stream_claims_and_closes(self) -> None:
        closed: list[bool] = []

        async def _source() -> AsyncIterator[str]:
            try:
                yield "hello"
                yield " world"
            finally:
                closed.append(True)

        result = StreamingPatternResult(text_stream=_source())
        events = [ev async for ev in result.structured_stream]
        assert events == []
        assert closed == [True]
        with pytest.raises(RuntimeError, match="already been claimed"):
            await anext(result.text_stream)
