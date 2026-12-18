"""Tests for the two-tier JSON Schema tool-argument validator (Item A).

Tier A is the always-available, dependency-free subset validator; Tier B uses the
optional ``jsonschema`` package. Per jsonschema's own docs the exact error
*wording* is not public API, so these tests assert pass/fail (return value is
``None`` vs. not ``None``) rather than message text.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from types import MappingProxyType
from typing import Any

import pytest

from executionkit._mock import MockProvider
from executionkit.patterns._tool_dispatch import validate_tool_arguments
from executionkit.patterns.react_loop import (
    _schema_needs_tier_b,
    _subset_validate_tool_args,
    _validate_tool_args,
    react_loop,
)
from executionkit.provider import LLMResponse, ToolCall
from executionkit.types import PatternResult, Tool

# ---------------------------------------------------------------------------
# Tier A — subset validator (always available)
# ---------------------------------------------------------------------------


def test_subset_validator_rejects_missing_required() -> None:
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }
    assert _subset_validate_tool_args(schema, {}) is not None


def test_subset_validator_rejects_extra_field() -> None:
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": [],
        "additionalProperties": False,
    }
    assert _subset_validate_tool_args(schema, {"query": "x", "extra": 1}) is not None


def test_subset_validator_rejects_wrong_top_level_type() -> None:
    schema = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": [],
    }
    assert _subset_validate_tool_args(schema, {"count": "not-an-int"}) is not None
    assert _subset_validate_tool_args(schema, {"count": 5}) is None


# ---------------------------------------------------------------------------
# Tier B — jsonschema (skipped when the optional package is absent)
# ---------------------------------------------------------------------------


def test_jsonschema_tier_validates_nested_object() -> None:
    pytest.importorskip("jsonschema")
    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            }
        },
        "required": ["user"],
    }
    # Nested required field missing: Tier A passes (user is a dict), Tier B fails.
    assert _validate_tool_args(schema, {"user": {}}) is not None
    assert _validate_tool_args(schema, {"user": {"name": "ada"}}) is None


def test_jsonschema_tier_validates_enum() -> None:
    pytest.importorskip("jsonschema")
    schema = {
        "type": "object",
        "properties": {"color": {"type": "string", "enum": ["red", "green"]}},
        "required": ["color"],
    }
    assert _validate_tool_args(schema, {"color": "blue"}) is not None
    assert _validate_tool_args(schema, {"color": "red"}) is None


def test_jsonschema_tier_validates_minimum_maximum() -> None:
    pytest.importorskip("jsonschema")
    schema = {
        "type": "object",
        "properties": {"age": {"type": "integer", "minimum": 0, "maximum": 120}},
        "required": ["age"],
    }
    assert _validate_tool_args(schema, {"age": 200}) is not None
    assert _validate_tool_args(schema, {"age": -1}) is not None
    assert _validate_tool_args(schema, {"age": 30}) is None


def test_jsonschema_tier_validates_pattern_regex() -> None:
    pytest.importorskip("jsonschema")
    schema = {
        "type": "object",
        "properties": {"code": {"type": "string", "pattern": "^[A-Z]{3}$"}},
        "required": ["code"],
    }
    assert _validate_tool_args(schema, {"code": "abc"}) is not None
    assert _validate_tool_args(schema, {"code": "ABC"}) is None


def test_falls_back_to_tier_a_when_jsonschema_absent(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "jsonschema":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    # Reset the one-time notice flag (on the real submodule, not the function the
    # patterns package re-exports under the same name) so the notice fires here.
    react_loop_module = sys.modules["executionkit.patterns.react_loop"]
    monkeypatch.setattr(react_loop_module, "_subset_validator_warned", False)

    schema = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": ["count"],
    }
    # A Tier-A-only schema (no enum/min/max/etc.) still validates fine on the
    # default (no-jsonschema) path, and the one-time notice still fires.
    with caplog.at_level(logging.DEBUG, logger="executionkit.patterns.react_loop"):
        assert _validate_tool_args(schema, {"count": 5}) is None
    assert any("subset validator" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# _schema_needs_tier_b — pure schema-shape check (Item EK-4)
# ---------------------------------------------------------------------------


def test_schema_needs_tier_b_false_for_tier_a_only_schema() -> None:
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }
    assert _schema_needs_tier_b(schema) is False


def test_schema_needs_tier_b_true_for_top_level_enum() -> None:
    schema = {
        "type": "object",
        "properties": {"color": {"type": "string", "enum": ["red", "green"]}},
    }
    assert _schema_needs_tier_b(schema) is True


def test_schema_needs_tier_b_true_for_nested_object_property() -> None:
    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {"age": {"type": "integer", "maximum": 120}},
            }
        },
    }
    assert _schema_needs_tier_b(schema) is True


def test_schema_needs_tier_b_true_for_array_items() -> None:
    schema = {
        "type": "array",
        "items": {"type": "string", "pattern": "^[A-Z]+$"},
    }
    assert _schema_needs_tier_b(schema) is True


def test_schema_needs_tier_b_true_for_array_of_plain_objects() -> None:
    """Tier A's subset validator never descends into array items, so any
    object-shaped item (even with only plain property types) is unchecked."""
    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
        },
    }
    assert _schema_needs_tier_b(schema) is True


def test_schema_needs_tier_b_true_for_array_of_scalars() -> None:
    """_check_arg_type never inspects `items` at all — even a plain scalar
    item type is unchecked by Tier A, so it must require Tier B too."""
    schema = {"type": "array", "items": {"type": "string"}}
    assert _schema_needs_tier_b(schema) is True


def test_schema_needs_tier_b_false_for_array_without_items() -> None:
    """No `items` constraint at all means there's nothing for Tier B to add."""
    schema = {"type": "array"}
    assert _schema_needs_tier_b(schema) is False


def test_schema_needs_tier_b_handles_boolean_schemas() -> None:
    """JSON Schema draft 6+ permits a bare boolean as a (sub)schema:
    `True` accepts anything (no Tier B needed), `False` rejects everything
    (which Tier A cannot enforce)."""
    assert _schema_needs_tier_b(True) is False
    assert _schema_needs_tier_b(False) is True

    schema = {
        "type": "object",
        "properties": {"foo": True, "bar": False},
    }
    assert _schema_needs_tier_b(schema) is True

    schema_only_true = {"type": "object", "properties": {"foo": True}}
    assert _schema_needs_tier_b(schema_only_true) is False


def test_schema_needs_tier_b_handles_malformed_schema_without_crashing() -> None:
    """A malformed, non-Mapping/non-bool (sub)schema must fail closed rather
    than raise AttributeError/TypeError from `.get()`/`in` on a non-Mapping."""
    assert _schema_needs_tier_b(42) is True
    assert _schema_needs_tier_b(None) is True
    schema = {"type": "object", "properties": "not-a-mapping"}
    assert _schema_needs_tier_b(schema) is False


# ---------------------------------------------------------------------------
# Fail-closed — Tier-B-only constraints must be REJECTED, not silently passed,
# when jsonschema is unavailable (Item EK-4).
# ---------------------------------------------------------------------------


def test_fails_closed_on_enum_violation_when_jsonschema_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An enum violation must be rejected even without jsonschema installed.

    Before the fail-closed fix, Tier A does not understand ``enum`` at all, so
    it silently accepted any string value — including ones outside the enum.
    """
    # Patch the attribute on the real submodule object (not by string import
    # path): the patterns package re-exports a `react_loop` *function* under
    # the same name as this module, so the string-path form of setattr
    # resolves to that function instead of the module.
    react_loop_module = sys.modules["executionkit.patterns.react_loop"]
    monkeypatch.setattr(react_loop_module, "_jsonschema_available", lambda: False)
    schema = {
        "type": "object",
        "properties": {"color": {"type": "string", "enum": ["red", "green"]}},
        "required": ["color"],
    }
    error = _validate_tool_args(schema, {"color": "blue"})
    assert error is not None
    assert "jsonschema" in error.lower()


def test_fails_closed_on_nested_maximum_violation_when_jsonschema_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A nested ``maximum`` violation must be rejected without jsonschema.

    Tier A only checks top-level property types, so a nested numeric bound is
    invisible to it; the schema-shape check must catch this and fail closed
    with an actionable error instead of rubber-stamping the arguments.
    """
    react_loop_module = sys.modules["executionkit.patterns.react_loop"]
    monkeypatch.setattr(react_loop_module, "_jsonschema_available", lambda: False)
    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {"age": {"type": "integer", "maximum": 120}},
                "required": ["age"],
            }
        },
        "required": ["user"],
    }
    error = _validate_tool_args(schema, {"user": {"age": 200}})
    assert error is not None
    assert "jsonschema" in error.lower()


def test_tier_a_only_schema_still_validates_when_jsonschema_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schema using only Tier-A-expressible constraints is unaffected.

    The fail-closed check must not raise false positives for schemas that Tier
    A can fully validate on its own (required fields, additionalProperties,
    and top-level types) — only schemas that *need* Tier B should be rejected.
    """
    react_loop_module = sys.modules["executionkit.patterns.react_loop"]
    monkeypatch.setattr(react_loop_module, "_jsonschema_available", lambda: False)
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
        "additionalProperties": False,
    }
    assert _validate_tool_args(schema, {"query": "hello"}) is None
    assert _validate_tool_args(schema, {}) is not None
    assert _validate_tool_args(schema, {"query": "hi", "extra": 1}) is not None


# ---------------------------------------------------------------------------
# Integration — invalid args become observations, not exceptions
# ---------------------------------------------------------------------------


async def test_validation_errors_become_observations_not_exceptions() -> None:
    async def _execute(query: str) -> str:
        return "ran"

    tool = Tool(
        name="search",
        description="Search the web",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        execute=_execute,
    )
    invalid_call = LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=(ToolCall(id="tc1", name="search", arguments={"wrong": "x"}),),
        usage=MappingProxyType({"prompt_tokens": 5, "completion_tokens": 5}),
    )
    final = LLMResponse(
        content="done",
        finish_reason="stop",
        tool_calls=(),
        usage=MappingProxyType({"prompt_tokens": 5, "completion_tokens": 5}),
    )
    provider = MockProvider(responses=[invalid_call, final])

    # Invalid args must not raise — they become an error observation and the
    # loop continues to a final answer.
    result = await react_loop(provider, "go", tools=[tool])
    assert isinstance(result, PatternResult)
    assert result.value == "done"
    assert result.metadata["tool_calls_made"] == 1


# ---------------------------------------------------------------------------
# EK-01 — list-valued JSON Schema ``type`` (nullable parameters)
# ---------------------------------------------------------------------------


def _nullable_schema(*types: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"value": {"type": list(types)}},
        "required": [],
    }


def test_subset_validator_nullable_string() -> None:
    schema = _nullable_schema("string", "null")
    assert _subset_validate_tool_args(schema, {"value": "x"}) is None
    assert _subset_validate_tool_args(schema, {"value": None}) is None
    assert _subset_validate_tool_args(schema, {"value": 5}) is not None


def test_subset_validator_nullable_integer_rejects_bool() -> None:
    schema = _nullable_schema("integer", "null")
    assert _subset_validate_tool_args(schema, {"value": 3}) is None
    assert _subset_validate_tool_args(schema, {"value": None}) is None
    assert _subset_validate_tool_args(schema, {"value": True}) is not None


def test_subset_validator_list_type_unknown_only_is_skipped() -> None:
    schema = _nullable_schema("frobnicate")
    assert _subset_validate_tool_args(schema, {"value": 5}) is None


def test_subset_validator_null_alone_requires_none() -> None:
    schema = _nullable_schema("null")
    assert _subset_validate_tool_args(schema, {"value": None}) is None
    assert _subset_validate_tool_args(schema, {"value": "x"}) is not None


async def test_react_loop_runs_tool_with_nullable_parameter() -> None:
    seen: list[Any] = []

    async def _execute(value: str | None = None) -> str:
        seen.append(value)
        return "ran"

    tool = Tool(
        name="lookup",
        description="Lookup",
        parameters=_nullable_schema("string", "null"),
        execute=_execute,
    )
    call = LLMResponse(
        content="",
        finish_reason="tool_calls",
        tool_calls=(ToolCall(id="tc1", name="lookup", arguments={"value": None}),),
        usage=MappingProxyType({"prompt_tokens": 5, "completion_tokens": 5}),
    )
    final = LLMResponse(
        content="done",
        finish_reason="stop",
        tool_calls=(),
        usage=MappingProxyType({"prompt_tokens": 5, "completion_tokens": 5}),
    )
    result = await react_loop(MockProvider(responses=[call, final]), "go", tools=[tool])
    assert result.value == "done"
    assert seen == [None]


# ---------------------------------------------------------------------------
# Malformed / boolean property subschemas must not crash Tier A
# ---------------------------------------------------------------------------


def test_validate_true_property_subschema_accepts_anything() -> None:
    schema = {"type": "object", "properties": {"x": True}}
    assert validate_tool_arguments(schema, {"x": 1}) is None


def test_validate_false_property_subschema_fails_closed_without_jsonschema() -> None:
    schema = {"type": "object", "properties": {"x": False}}
    error = validate_tool_arguments(
        schema, {"x": 1}, jsonschema_available=lambda: False
    )
    assert error is not None
    assert "jsonschema" in error


def test_subset_validator_skips_non_string_non_list_type() -> None:
    schema = {"type": "object", "properties": {"x": {"type": {"a": 1}}}}
    assert _subset_validate_tool_args(schema, {"x": 1}) is None


# ---------------------------------------------------------------------------
# JSON Schema ``integer`` / ``number`` type matching (Tier A)
# ---------------------------------------------------------------------------


class TestIntegerTypeMatching:
    @pytest.mark.parametrize("value", [3, 0, -7, 3.0, -2.0, 1e3])
    def test_integer_accepts_integral_values(self, value: Any) -> None:
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        assert _subset_validate_tool_args(schema, {"n": value}) is None

    @pytest.mark.parametrize(
        "value", [3.5, float("nan"), float("inf"), True, False, "3", None]
    )
    def test_integer_rejects_non_integral_values(self, value: Any) -> None:
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        error = _subset_validate_tool_args(schema, {"n": value})
        assert error is not None
        assert "expected type 'integer'" in error

    def test_number_still_rejects_bool(self) -> None:
        schema = {"type": "object", "properties": {"n": {"type": "number"}}}
        assert _subset_validate_tool_args(schema, {"n": True}) is not None
        assert _subset_validate_tool_args(schema, {"n": 1.5}) is None

    def test_list_typed_integer_accepts_integral_float(self) -> None:
        schema = {
            "type": "object",
            "properties": {"n": {"type": ["integer", "null"]}},
        }
        assert _subset_validate_tool_args(schema, {"n": 3.0}) is None
        assert _subset_validate_tool_args(schema, {"n": None}) is None
        error = _subset_validate_tool_args(schema, {"n": 3.5})
        assert error is not None
        assert "'integer' or 'null'" in error
        assert _subset_validate_tool_args(schema, {"n": True}) is not None

    def test_unknown_or_non_string_type_is_skipped(self) -> None:
        for declared in ("mystery", 5, [], ["mystery"]):
            schema = {"type": "object", "properties": {"n": {"type": declared}}}
            assert _subset_validate_tool_args(schema, {"n": "x"}) is None
