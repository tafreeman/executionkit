"""Tests for native schema output, validation, and in-loop repair in react_loop()."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, TypedDict

import pytest

from executionkit import react_loop_sync
from executionkit._mock import MockProvider
from executionkit.errors import BudgetExhaustedError, MaxIterationsError, PatternError
from executionkit.patterns.react_loop import react_loop
from executionkit.provider import LLMResponse, ToolCall
from executionkit.types import TerminationReason, TokenUsage, Tool

# ---------------------------------------------------------------------------
# Fixtures / test models (module-level for get_type_hints)
# ---------------------------------------------------------------------------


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


def _tool_response(city: str = "Austin") -> LLMResponse:
    return LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=(
            ToolCall(id="tc1", name="lookup_weather", arguments={"city": city}),
        ),
        usage=MappingProxyType({"prompt_tokens": 10, "completion_tokens": 5}),
    )


def _text_response(
    content: str, prompt_tokens: int = 12, completion_tokens: int = 8
) -> LLMResponse:
    return LLMResponse(
        content=content,
        finish_reason="stop",
        tool_calls=(),
        usage=MappingProxyType(
            {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}
        ),
    )


# ---------------------------------------------------------------------------
# Typed schema hydration
# ---------------------------------------------------------------------------


class TestReactLoopSchemaHydration:
    async def test_dataclass_schema_hydrates_after_tool_call(self) -> None:
        provider = MockProvider(
            responses=[
                _tool_response("Austin"),
                _text_response('{"city": "Austin", "temp_c": 21}'),
            ]
        )
        result = await react_loop(
            provider,
            "What is the weather in Austin?",
            tools=[_make_lookup_tool()],
            schema=_WeatherReport,
        )

        assert result.value == _WeatherReport(city="Austin", temp_c=21)
        assert isinstance(result.value, _WeatherReport)
        assert result.metadata["rounds"] == 2
        assert result.metadata["tool_calls_made"] == 1
        assert result.metadata["output_repair_attempts"] == 0
        assert result.metadata["schema_name"] == "_WeatherReport"
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["validated"] is True
        assert result.metadata["termination_reason"] is TerminationReason.NATURAL
        # response_format is forwarded alongside tools on every provider call
        assert len(provider.calls) == 2
        for call in provider.calls:
            assert call.tools is not None
            assert call.kwargs["response_format"]["type"] == "json_schema"
            assert (
                call.kwargs["response_format"]["json_schema"]["name"]
                == "_WeatherReport"
            )

    async def test_typeddict_schema_validates_and_returns_dict(self) -> None:
        provider = MockProvider(
            responses=[_text_response('{"city": "Paris", "temp_c": 18}')]
        )
        result = await react_loop(provider, "Weather?", schema=_WeatherTD)

        assert result.value == {"city": "Paris", "temp_c": 18}
        assert result.metadata["schema_name"] == "_WeatherTD"
        assert result.metadata["validated"] is True

    async def test_duck_typed_pydantic_v2_schema_hydrates(self) -> None:
        provider = MockProvider(
            responses=[_text_response('{"city": "Tokyo", "temp_c": 24}')]
        )
        result = await react_loop(provider, "Weather?", schema=_DuckPydanticReport)

        assert result.value == _DuckPydanticReport(city="Tokyo", temp_c=24)
        assert isinstance(result.value, _DuckPydanticReport)
        assert result.metadata["schema_name"] == "_DuckPydanticReport"
        assert result.metadata["validated"] is True

    async def test_raw_json_schema_mapping_validates(self) -> None:
        raw_schema: dict[str, Any] = {
            "title": "CityTemp",
            "type": "object",
            "properties": {"city": {"type": "string"}, "temp_c": {"type": "integer"}},
            "required": ["city", "temp_c"],
            "additionalProperties": False,
        }
        provider = MockProvider(
            responses=[_text_response('{"city": "Berlin", "temp_c": 15}')]
        )
        result = await react_loop(provider, "Weather?", schema=raw_schema)

        assert result.value == {"city": "Berlin", "temp_c": 15}
        assert result.metadata["schema_name"] == "CityTemp"
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["validated"] is True

    async def test_schema_name_and_strict_override(self) -> None:
        provider = MockProvider(
            responses=[_text_response('{"city": "Oslo", "temp_c": 5}')]
        )
        result = await react_loop(
            provider,
            "Weather?",
            schema=_WeatherReport,
            schema_name="weather_v1",
            strict=False,
        )

        assert result.value == _WeatherReport(city="Oslo", temp_c=5)
        assert result.metadata["schema_name"] == "weather_v1"
        rf = provider.calls[0].kwargs["response_format"]
        assert rf["json_schema"]["name"] == "weather_v1"
        assert rf["json_schema"]["strict"] is False

    async def test_response_format_false_omits_payload_but_still_validates(
        self,
    ) -> None:
        provider = MockProvider(
            responses=[
                _tool_response("Denver"),
                _text_response('```json\n{"city": "Denver", "temp_c": 12}\n```'),
            ]
        )
        result = await react_loop(
            provider,
            "Weather in Denver?",
            tools=[_make_lookup_tool()],
            schema=_WeatherReport,
            response_format=False,
        )

        assert result.value == _WeatherReport(city="Denver", temp_c=12)
        assert result.metadata["response_format_sent"] is False
        assert result.metadata["validated"] is True
        assert result.metadata["schema_name"] == "_WeatherReport"
        for call in provider.calls:
            assert "response_format" not in call.kwargs

    async def test_untyped_backwards_compatibility(self) -> None:
        provider = MockProvider(responses=[_text_response("plain text answer")])
        result = await react_loop(provider, "Say hi")

        assert result.value == "plain text answer"
        assert result.metadata["output_repair_attempts"] == 0
        assert result.metadata["schema_name"] is None
        assert result.metadata["response_format_sent"] is False
        assert result.metadata["validated"] is False
        assert "response_format" not in provider.calls[0].kwargs

    def test_react_loop_sync_supports_schema(self) -> None:
        provider = MockProvider(
            responses=[_text_response('{"city": "Rome", "temp_c": 26}')]
        )
        result = react_loop_sync(provider, "Weather?", schema=_WeatherReport)
        assert result.value == _WeatherReport(city="Rome", temp_c=26)


# ---------------------------------------------------------------------------
# Fail-fast validation before any LLM call
# ---------------------------------------------------------------------------


class TestReactLoopSchemaFailFast:
    async def test_invalid_schema_fails_before_llm_call(self) -> None:
        provider = MockProvider(responses=[_text_response("{}")])
        with pytest.raises(TypeError, match="schema must be"):
            await react_loop(provider, "hi", schema=12345)  # type: ignore[call-overload]
        assert provider.calls == []

    async def test_invalid_response_format_fails_before_llm_call(self) -> None:
        provider = MockProvider(responses=[_text_response("{}")])
        with pytest.raises(TypeError, match="response_format"):
            await react_loop(
                provider,
                "hi",
                schema=_WeatherReport,
                response_format="invalid",  # type: ignore[call-overload]
            )
        assert provider.calls == []

    async def test_negative_max_output_retries_fails_before_llm_call(self) -> None:
        provider = MockProvider(responses=[_text_response("{}")])
        with pytest.raises(ValueError, match="max_output_retries"):
            await react_loop(
                provider,
                "hi",
                schema=_WeatherReport,
                max_output_retries=-1,
            )
        assert provider.calls == []


# ---------------------------------------------------------------------------
# In-loop repair, validator, retries, and budget/round caps
# ---------------------------------------------------------------------------


class TestReactLoopOutputRepair:
    async def test_invalid_json_triggers_repair_and_succeeds(self) -> None:
        provider = MockProvider(
            responses=[
                _text_response("not valid json at all"),
                _text_response('{"city": "Austin", "temp_c": 21}'),
            ]
        )
        result = await react_loop(
            provider,
            "Weather?",
            schema=_WeatherReport,
            max_output_retries=2,
        )

        assert result.value == _WeatherReport(city="Austin", temp_c=21)
        assert result.metadata["rounds"] == 2
        assert result.metadata["output_repair_attempts"] == 1
        assert result.metadata["validated"] is True
        # Second call received the failed assistant output and the repair user message
        second_call_messages = provider.calls[1].messages
        assert second_call_messages[-2] == {
            "role": "assistant",
            "content": "not valid json at all",
        }
        assert second_call_messages[-1]["role"] == "user"
        assert "JSON parse failed" in second_call_messages[-1]["content"]

    async def test_schema_validation_error_triggers_repair_with_exact_error(
        self,
    ) -> None:
        provider = MockProvider(
            responses=[
                _text_response('{"city": "Austin", "temp_c": "hot"}'),
                _text_response('{"city": "Austin", "temp_c": 35}'),
            ]
        )
        result = await react_loop(
            provider,
            "Weather?",
            schema=_WeatherReport,
            max_output_retries=2,
        )

        assert result.value == _WeatherReport(city="Austin", temp_c=35)
        assert result.metadata["output_repair_attempts"] == 1
        repair_msg = provider.calls[1].messages[-1]["content"]
        assert "temp_c" in repair_msg

    async def test_validator_triggers_repair_and_receives_hydrated_model(self) -> None:
        seen: list[_WeatherReport] = []

        def _check_temp(report: _WeatherReport) -> str | None:
            seen.append(report)
            if report.temp_c < -100 or report.temp_c > 70:
                return "temp_c must be between -100 and 70"
            return None

        provider = MockProvider(
            responses=[
                _text_response('{"city": "Austin", "temp_c": 999}'),
                _text_response('{"city": "Austin", "temp_c": 22}'),
            ]
        )
        result = await react_loop(
            provider,
            "Weather?",
            schema=_WeatherReport,
            validator=_check_temp,
            max_output_retries=2,
        )

        assert result.value == _WeatherReport(city="Austin", temp_c=22)
        assert seen == [
            _WeatherReport(city="Austin", temp_c=999),
            _WeatherReport(city="Austin", temp_c=22),
        ]
        assert result.metadata["output_repair_attempts"] == 1
        assert (
            "temp_c must be between -100 and 70"
            in provider.calls[1].messages[-1]["content"]
        )

    async def test_validator_only_without_schema_parses_json_and_repairs(self) -> None:
        def _must_be_ready(val: dict[str, Any] | list[Any]) -> str | None:
            if not isinstance(val, dict) or val.get("status") != "ready":
                return "status must be ready"
            return None

        provider = MockProvider(
            responses=[
                _text_response('{"status": "draft"}'),
                _text_response('{"status": "ready"}'),
            ]
        )
        result = await react_loop(provider, "Status?", validator=_must_be_ready)

        assert result.value == {"status": "ready"}
        assert result.metadata["output_repair_attempts"] == 1
        assert result.metadata["validated"] is True
        assert result.metadata["schema_name"] is None
        assert result.metadata["response_format_sent"] is False

    async def test_exhausting_retries_raises_pattern_error_with_cost_and_metadata(
        self,
    ) -> None:
        provider = MockProvider(
            responses=[
                _text_response("bad-1", prompt_tokens=10, completion_tokens=4),
                _text_response("bad-2", prompt_tokens=15, completion_tokens=6),
                _text_response("bad-3", prompt_tokens=20, completion_tokens=8),
            ]
        )
        with pytest.raises(PatternError, match="JSON parse failed") as exc_info:
            await react_loop(
                provider,
                "Weather?",
                schema=_WeatherReport,
                max_output_retries=2,
            )

        err = exc_info.value
        assert err.cost == TokenUsage(input_tokens=45, output_tokens=18, llm_calls=3)
        assert err.metadata["output_repair_attempts"] == 2
        assert err.metadata["rounds"] == 3
        assert err.metadata["schema_name"] == "_WeatherReport"
        assert err.metadata["response_format_sent"] is True
        assert err.metadata["validated"] is False
        assert isinstance(err.metadata["messages"], tuple)

    async def test_max_output_retries_zero_does_not_retry(self) -> None:
        provider = MockProvider(
            responses=[
                _text_response("not json", prompt_tokens=10, completion_tokens=5)
            ]
        )
        with pytest.raises(PatternError, match="JSON parse failed") as exc_info:
            await react_loop(
                provider,
                "Weather?",
                schema=_WeatherReport,
                max_output_retries=0,
            )

        assert len(provider.calls) == 1
        assert exc_info.value.cost == TokenUsage(
            input_tokens=10, output_tokens=5, llm_calls=1
        )
        assert exc_info.value.metadata["output_repair_attempts"] == 0

    async def test_repair_turns_count_against_max_rounds(self) -> None:
        provider = MockProvider(
            responses=[
                _tool_response("Austin"),
                _text_response("still not json"),
            ]
        )
        with pytest.raises(MaxIterationsError) as exc_info:
            await react_loop(
                provider,
                "Weather?",
                tools=[_make_lookup_tool()],
                schema=_WeatherReport,
                max_rounds=2,
                max_output_retries=3,
            )

        assert exc_info.value.metadata["rounds"] == 2
        assert exc_info.value.metadata["output_repair_attempts"] == 0
        assert (
            exc_info.value.metadata["termination_reason"]
            is TerminationReason.MAX_ITERATIONS
        )
        assert exc_info.value.cost.llm_calls == 2

    async def test_repair_turns_count_against_max_cost(self) -> None:
        provider = MockProvider(
            responses=[
                _text_response("not json", prompt_tokens=10, completion_tokens=5),
                _text_response('{"city": "Austin", "temp_c": 21}'),
            ]
        )
        with pytest.raises(BudgetExhaustedError) as exc_info:
            await react_loop(
                provider,
                "Weather?",
                schema=_WeatherReport,
                max_output_retries=2,
                max_cost=TokenUsage(llm_calls=1),
            )

        assert len(provider.calls) == 1
        assert exc_info.value.cost == TokenUsage(
            input_tokens=10, output_tokens=5, llm_calls=1
        )
