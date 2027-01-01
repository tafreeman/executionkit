"""Tests for the structured() pattern.

All tests use MockProvider exclusively — no real API calls are made.
Covers: JSON parsing, fenced-code extraction, repair on failure,
validator-triggered repair, and retry exhaustion.
"""

from __future__ import annotations

import dataclasses
import enum
import gc
import types
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, Required, TypedDict

import pytest

import executionkit
from executionkit import _json_schema
from executionkit._mock import MockProvider
from executionkit.errors import BudgetExhaustedError
from executionkit.patterns import _schema as schema_mod
from executionkit.patterns.structured import structured
from executionkit.provider import LLMResponse, PatternError, Provider
from executionkit.types import TokenUsage

# ---------------------------------------------------------------------------
# structured()
# ---------------------------------------------------------------------------


class TestStructuredPattern:
    async def test_structured_returns_parsed_json(self) -> None:

        provider = MockProvider(responses=['{"answer": 42}'])
        result = await structured(provider, "Return an answer")
        assert result.value == {"answer": 42}
        assert result.metadata["parse_attempts"] == 1
        assert result.metadata["repair_attempts"] == 0
        assert result.metadata["validated"] is True

    async def test_structured_extracts_object_after_leading_citation(self) -> None:
        # EK-02: a leading "[1]" citation used to be returned instead of the
        # object, and an unclosed "[" used to force a retry.
        provider = MockProvider(responses=['See [1] for details: {"answer": 2}'])
        result = await structured(provider, "Return an answer", max_retries=0)
        assert result.value == {"answer": 2}
        assert result.metadata["parse_attempts"] == 1

    async def test_structured_extracts_object_after_unclosed_bracket(self) -> None:
        provider = MockProvider(responses=['Step [1 of 2: {"a": 1}'])
        result = await structured(provider, "Return an answer", max_retries=0)
        assert result.value == {"a": 1}
        assert result.metadata["parse_attempts"] == 1

    async def test_structured_repairs_invalid_json(self) -> None:

        provider = MockProvider(responses=["not json", '{"answer": 42}'])
        result = await structured(provider, "Return an answer", max_retries=1)
        assert result.value == {"answer": 42}
        assert result.metadata["parse_attempts"] == 2
        assert result.metadata["repair_attempts"] == 1

    async def test_structured_validator_triggers_repair(self) -> None:

        provider = MockProvider(
            responses=['{"status": "draft"}', '{"status": "ready"}']
        )

        def validator(value: dict[str, Any] | list[Any]) -> str | None:
            if not isinstance(value, dict):
                return "value must be an object"
            if value["status"] != "ready":
                return "status must be ready"
            return None

        result = await structured(
            provider,
            "Return a ready status",
            validator=validator,
            max_retries=1,
        )
        assert result.value == {"status": "ready"}
        assert result.metadata["validated"] is True
        assert result.metadata["repair_attempts"] == 1

    async def test_structured_accepts_fenced_json(self) -> None:

        provider = MockProvider(responses=['```json\n{"answer": 42}\n```'])
        result = await structured(provider, "Return an answer")
        assert result.value == {"answer": 42}

    async def test_structured_raises_after_retries_exhausted(self) -> None:

        provider = MockProvider(responses=["still not json", "still not json"])
        with pytest.raises(PatternError, match="JSON parse failed"):
            await structured(provider, "Return an answer", max_retries=1)


# ---------------------------------------------------------------------------
# Schema fixtures (module-level so get_type_hints resolves forward refs)
# ---------------------------------------------------------------------------


class _Role(enum.Enum):
    ADMIN = "admin"
    MEMBER = "member"


@dataclass
class _Address:
    city: str
    zip_code: str


@dataclass
class _User:
    name: str
    age: int
    score: float = 0.0
    nickname: str | None = None


@dataclass
class _RichProfile:
    user: _User
    address: _Address
    role: _Role
    tier: Literal["free", "pro"]
    tags: list[str]
    flags: tuple[bool, ...]
    label: Annotated[str, "display label"]
    computed: str = field(default="derived", init=False)


class _StrictUserTD(TypedDict):
    name: str
    age: int


class _PartialUserTD(TypedDict, total=False):
    name: Required[str]
    nickname: NotRequired[str | None]
    address: _Address


@dataclass
class _RecursiveNode:
    value: int
    next_node: _RecursiveNode | None = None


@dataclass
class _AnyFieldDC:
    payload: Any


@dataclass
class _SetFieldDC:
    items: set[int]


@dataclass
class _BareListDC:
    items: list  # type: ignore[type-arg]


@dataclass
class _FixedTupleDC:
    pair: tuple[int, str]


class _ArbitraryClass:
    pass


@dataclass
class _CustomClassDC:
    thing: _ArbitraryClass


@dataclass
class _LiteralIntDC:
    code: Literal[1, 2]


class _DuckPydanticUser:
    """Minimal duck-typed Pydantic v2 model (no pydantic import needed)."""

    def __init__(self, *, name: str, age: int) -> None:
        self.name = name
        self.age = age

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, _DuckPydanticUser)
            and self.name == other.name
            and self.age == other.age
        )

    @classmethod
    def model_json_schema(cls) -> dict[str, Any]:
        return {
            "title": "_DuckPydanticUser",
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "age": {"type": "integer"},
            },
            "required": ["name", "age"],
        }

    @classmethod
    def model_validate(cls, data: Any) -> _DuckPydanticUser:
        if not isinstance(data, dict):
            raise ValueError("Input should be a valid dictionary")
        name = data.get("name")
        age = data.get("age")
        if not isinstance(name, str):
            raise ValueError("name: Input should be a valid string")
        if isinstance(age, bool) or not isinstance(age, int):
            raise ValueError("age: Input should be a valid integer")
        return cls(name=name, age=age)


# ---------------------------------------------------------------------------
# Backwards compatibility & metadata
# ---------------------------------------------------------------------------


class TestStructuredSchemaBackwardsCompat:
    async def test_no_schema_omits_response_format_and_records_metadata(self) -> None:
        provider = MockProvider(responses=['{"answer": 42}'])
        result = await structured(provider, "Return an answer")

        assert result.value == {"answer": 42}
        assert "response_format" not in provider.calls[0].kwargs
        assert result.metadata["response_format_sent"] is False
        assert result.metadata["schema_name"] is None


# ---------------------------------------------------------------------------
# Stdlib dataclass and TypedDict schemas
# ---------------------------------------------------------------------------


class TestStructuredStdlibSchemas:
    async def test_dataclass_sends_response_format_and_hydrates(self) -> None:
        provider = MockProvider(
            responses=['{"name": "Alice", "age": 32, "score": 9.5, "nickname": null}']
        )
        result = await structured(provider, "Extract user", schema=_User)

        assert result.value == _User(name="Alice", age=32, score=9.5, nickname=None)
        assert isinstance(result.value, _User)
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] == "_User"
        assert result.metadata["validated"] is True
        assert result.metadata["repair_attempts"] == 0

        sent_rf = provider.calls[0].kwargs["response_format"]
        assert sent_rf["type"] == "json_schema"
        assert sent_rf["json_schema"]["name"] == "_User"
        assert sent_rf["json_schema"]["strict"] is True
        json_schema = sent_rf["json_schema"]["schema"]
        assert json_schema["type"] == "object"
        assert json_schema["additionalProperties"] is False
        assert set(json_schema["required"]) == {"name", "age", "score", "nickname"}
        assert json_schema["properties"]["name"] == {"type": "string"}
        assert json_schema["properties"]["age"] == {"type": "integer"}
        assert json_schema["properties"]["score"] == {"type": "number"}
        assert json_schema["properties"]["nickname"] == {
            "anyOf": [{"type": "string"}, {"type": "null"}]
        }

    async def test_dataclass_nested_enum_literal_list_tuple_annotated(self) -> None:
        payload = (
            '{"user": {"name": "Bob", "age": 40, "score": 3, "nickname": "B"},'
            ' "address": {"city": "NYC", "zip_code": "10001"},'
            ' "role": "admin",'
            ' "tier": "pro",'
            ' "tags": ["a", "b"],'
            ' "flags": [true, false],'
            ' "label": "VIP"}'
        )
        provider = MockProvider(responses=[payload])
        result = await structured(
            provider,
            "Extract profile",
            schema=_RichProfile,
            schema_name="rich_profile",
        )

        profile = result.value
        assert isinstance(profile, _RichProfile)
        assert profile.user == _User(name="Bob", age=40, score=3.0, nickname="B")
        assert isinstance(profile.user.score, float)
        assert profile.address == _Address(city="NYC", zip_code="10001")
        assert profile.role is _Role.ADMIN
        assert profile.tier == "pro"
        assert profile.tags == ["a", "b"]
        assert profile.flags == (True, False)
        assert profile.label == "VIP"
        assert profile.computed == "derived"
        assert result.metadata["schema_name"] == "rich_profile"

        sent_rf = provider.calls[0].kwargs["response_format"]
        assert sent_rf["json_schema"]["name"] == "rich_profile"
        props = sent_rf["json_schema"]["schema"]["properties"]
        assert "computed" not in props
        assert props["role"] == {"enum": ["admin", "member"], "type": "string"}
        assert props["tier"] == {"enum": ["free", "pro"], "type": "string"}
        assert props["tags"] == {"type": "array", "items": {"type": "string"}}
        assert props["flags"] == {"type": "array", "items": {"type": "boolean"}}

    async def test_dataclass_strict_false_marks_only_non_default_required(self) -> None:
        provider = MockProvider(responses=['{"name": "Alice", "age": 32}'])
        result = await structured(
            provider,
            "Extract user",
            schema=_User,
            strict=False,
        )

        assert result.value == _User(name="Alice", age=32, score=0.0, nickname=None)
        sent_rf = provider.calls[0].kwargs["response_format"]
        assert sent_rf["json_schema"]["strict"] is False
        assert sent_rf["json_schema"]["schema"]["required"] == ["name", "age"]

    async def test_dataclass_rejects_bool_for_int_and_literal_int(self) -> None:
        provider = MockProvider(responses=['{"code": true}', '{"code": 1}'])
        result = await structured(
            provider, "Pick code", schema=_LiteralIntDC, max_retries=1
        )
        assert result.value == _LiteralIntDC(code=1)
        assert result.metadata["repair_attempts"] == 1

    async def test_dataclass_validation_errors_trigger_repair(self) -> None:
        provider = MockProvider(
            responses=[
                '{"name": "Alice", "age": true}',
                '{"name": "Alice", "age": 30, "extra": 1}',
                '{"name": "Alice", "age": 30}',
            ]
        )
        result = await structured(provider, "Extract user", schema=_User, max_retries=2)
        assert result.value == _User(name="Alice", age=30)
        assert result.metadata["repair_attempts"] == 2
        assert "expected integer, got bool" in provider.calls[1].messages[0]["content"]
        assert "unexpected field 'extra'" in provider.calls[2].messages[0]["content"]
        # response_format forwarded on every repair call too
        for call in provider.calls:
            assert call.kwargs["response_format"]["type"] == "json_schema"

    async def test_typeddict_strict_and_partial(self) -> None:
        provider = MockProvider(responses=['{"name": "Cara", "age": 28}'])
        result = await structured(provider, "Extract user", schema=_StrictUserTD)
        assert result.value == {"name": "Cara", "age": 28}
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] == "_StrictUserTD"
        sent_schema = provider.calls[0].kwargs["response_format"]["json_schema"][
            "schema"
        ]
        assert sent_schema["additionalProperties"] is False
        assert sent_schema["required"] == ["name", "age"]

        partial_provider = MockProvider(
            responses=[
                '{"nickname": "missing name"}',
                '{"name": "Dan", "address": {"city": "LA", "zip_code": "90001"}}',
            ]
        )
        partial_result = await structured(
            partial_provider,
            "Extract partial user",
            schema=_PartialUserTD,
            strict=False,
            max_retries=1,
        )
        assert partial_result.value == {
            "name": "Dan",
            "address": _Address(city="LA", zip_code="90001"),
        }
        assert partial_result.metadata["repair_attempts"] == 1
        partial_schema = partial_provider.calls[0].kwargs["response_format"][
            "json_schema"
        ]["schema"]
        assert partial_schema["required"] == ["name"]

    @pytest.mark.parametrize(
        "bad_schema",
        [
            _AnyFieldDC,
            _SetFieldDC,
            _BareListDC,
            _FixedTupleDC,
            _CustomClassDC,
            _User(name="x", age=1),
            int,
        ],
    )
    async def test_unsupported_schema_raises_before_provider_call(
        self, bad_schema: Any
    ) -> None:
        provider = MockProvider(responses=['{"ok": true}'])
        with pytest.raises((TypeError, ValueError)):
            await structured(provider, "Extract", schema=bad_schema)
        assert provider.call_count == 0

    async def test_recursive_dataclass_raises_before_provider_call(self) -> None:
        provider = MockProvider(responses=['{"value": 1}'])
        with pytest.raises(ValueError, match="Recursive"):
            await structured(provider, "Extract", schema=_RecursiveNode)
        assert provider.call_count == 0

    async def test_invalid_schema_name_or_response_format_raises_before_call(
        self,
    ) -> None:
        provider = MockProvider(responses=['{"ok": true}'])
        with pytest.raises(ValueError, match="schema_name"):
            await structured(provider, "Extract", schema=_User, schema_name="   ")
        with pytest.raises(TypeError, match="response_format"):
            await structured(
                provider,
                "Extract",
                response_format=True,  # type: ignore[arg-type]
            )
        assert provider.call_count == 0


# ---------------------------------------------------------------------------
# Duck-typed Pydantic v2 models
# ---------------------------------------------------------------------------


class TestStructuredDuckTypedPydantic:
    async def test_duck_typed_pydantic_v2_model_succeeds_and_repairs(self) -> None:
        provider = MockProvider(
            responses=[
                '{"name": "Eve", "age": "not-an-int"}',
                '{"name": "Eve", "age": 25}',
            ]
        )
        result = await structured(
            provider,
            "Extract user",
            schema=_DuckPydanticUser,
            max_retries=1,
        )

        assert result.value == _DuckPydanticUser(name="Eve", age=25)
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] == "_DuckPydanticUser"
        assert result.metadata["repair_attempts"] == 1
        sent_rf = provider.calls[0].kwargs["response_format"]
        assert sent_rf["json_schema"]["schema"] == _DuckPydanticUser.model_json_schema()

    async def test_real_pydantic_v2_if_installed(self) -> None:
        pydantic = pytest.importorskip("pydantic")

        class RealUser(pydantic.BaseModel):
            name: str
            age: int

        provider = MockProvider(responses=['{"name": "Ada", "age": 36}'])
        result = await structured(provider, "Extract user", schema=RealUser)
        assert isinstance(result.value, RealUser)
        assert result.value.name == "Ada"
        assert result.value.age == 36
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] == "RealUser"

    def test_executionkit_never_imports_pydantic(self) -> None:
        pkg_root = Path(__file__).resolve().parents[2] / "executionkit"
        offenders: list[str] = []
        for py_file in pkg_root.rglob("*.py"):
            text = py_file.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith(("import pydantic", "from pydantic")):
                    offenders.append(f"{py_file.name}:{lineno}: {stripped}")
        assert offenders == []


# ---------------------------------------------------------------------------
# Raw JSON Schema dicts (Tier A & Tier B) and explicit response_format
# ---------------------------------------------------------------------------


class TestStructuredRawJsonSchemaAndResponseFormat:
    async def test_raw_dict_schema_tier_a_without_jsonschema(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(schema_mod, "_jsonschema_available", lambda: False)
        raw_schema = {
            "title": "FlatUser",
            "type": "object",
            "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
            "required": ["name", "age"],
            "additionalProperties": False,
        }
        provider = MockProvider(
            responses=['{"name": "Alice"}', '{"name": "Alice", "age": 30}']
        )
        result = await structured(
            provider, "Extract user", schema=raw_schema, max_retries=1
        )
        assert result.value == {"name": "Alice", "age": 30}
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] == "FlatUser"
        assert result.metadata["repair_attempts"] == 1

    async def test_raw_dict_schema_tier_a_fails_closed_on_tier_b_constraint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(schema_mod, "_jsonschema_available", lambda: False)
        raw_schema = {
            "type": "object",
            "properties": {"age": {"type": "integer", "minimum": 18}},
            "required": ["age"],
        }
        provider = MockProvider(responses=['{"age": 20}'])
        with pytest.raises(PatternError, match=r"executionkit\[jsonschema\]"):
            await structured(provider, "Extract age", schema=raw_schema, max_retries=0)

    async def test_raw_dict_schema_tier_b_with_jsonschema_installed(self) -> None:
        pytest.importorskip("jsonschema")
        raw_schema = {
            "type": "object",
            "properties": {
                "age": {"type": "integer", "minimum": 18},
                "code": {"type": "string", "pattern": "^[A-Z]{3}$"},
            },
            "required": ["age", "code"],
            "additionalProperties": False,
        }
        provider = MockProvider(
            responses=['{"age": 12, "code": "ABC"}', '{"age": 21, "code": "XYZ"}']
        )
        result = await structured(
            provider, "Extract record", schema=raw_schema, max_retries=1
        )
        assert result.value == {"age": 21, "code": "XYZ"}
        assert result.metadata["schema_name"] == "structured_output"
        assert result.metadata["repair_attempts"] == 1

    async def test_raw_dict_array_schema_tier_b(self) -> None:
        pytest.importorskip("jsonschema")
        raw_schema = {"type": "array", "items": {"type": "integer"}}
        provider = MockProvider(responses=['{"not": "array"}', "[1, 2, 3]"])
        result = await structured(
            provider, "Return numbers", schema=raw_schema, max_retries=1
        )
        assert result.value == [1, 2, 3]
        assert result.metadata["repair_attempts"] == 1

    async def test_explicit_response_format_json_object_forwarded_verbatim(
        self,
    ) -> None:
        provider = MockProvider(responses=["not json", '{"ok": true}'])
        rf = {"type": "json_object"}
        result = await structured(
            provider,
            "Return JSON",
            response_format=rf,
            max_retries=1,
        )
        assert result.value == {"ok": True}
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] is None
        assert provider.calls[0].kwargs["response_format"] == rf
        assert provider.calls[1].kwargs["response_format"] == rf

    async def test_response_format_false_disables_forwarding_but_hydrates(
        self,
    ) -> None:
        provider = MockProvider(responses=['{"name": "Zoe", "age": 22}'])
        result = await structured(
            provider,
            "Extract user",
            schema=_User,
            response_format=False,
        )
        assert result.value == _User(name="Zoe", age=22)
        assert "response_format" not in provider.calls[0].kwargs
        assert result.metadata["response_format_sent"] is False
        assert result.metadata["schema_name"] == "_User"


# ---------------------------------------------------------------------------
# Custom validator after schema, budget accounting, Provider & sync wrapper
# ---------------------------------------------------------------------------


class TestStructuredValidatorBudgetAndIntegration:
    async def test_validator_runs_after_schema_hydration(self) -> None:
        provider = MockProvider(
            responses=['{"name": "Kid", "age": 12}', '{"name": "Adult", "age": 21}']
        )

        def must_be_adult(user: _User) -> str | None:
            assert isinstance(user, _User)
            return "User must be at least 18" if user.age < 18 else None

        result = await structured(
            provider,
            "Extract adult user",
            schema=_User,
            validator=must_be_adult,
            max_retries=1,
        )
        assert result.value == _User(name="Adult", age=21)
        assert result.metadata["repair_attempts"] == 1
        assert "User must be at least 18" in provider.calls[1].messages[0]["content"]

    async def test_schema_repair_respects_max_cost_budget(self) -> None:
        provider = MockProvider(
            responses=[
                LLMResponse(
                    content='{"name": "Alice", "age": "bad"}',
                    usage={"prompt_tokens": 10, "completion_tokens": 5},
                ),
                LLMResponse(
                    content='{"name": "Alice", "age": 30}',
                    usage={"prompt_tokens": 10, "completion_tokens": 5},
                ),
            ]
        )
        with pytest.raises(BudgetExhaustedError) as exc_info:
            await structured(
                provider,
                "Extract user",
                schema=_User,
                max_retries=2,
                max_cost=TokenUsage(llm_calls=1),
            )
        assert exc_info.value.cost.llm_calls == 1
        assert exc_info.value.cost.input_tokens == 10
        assert exc_info.value.cost.output_tokens == 5

    def test_provider_build_payload_forwards_response_format(self) -> None:
        provider = Provider(base_url="https://api.example.com/v1", model="gpt-test")
        rf = {
            "type": "json_schema",
            "json_schema": {
                "name": "_User",
                "strict": True,
                "schema": {"type": "object", "properties": {}, "required": []},
            },
        }
        payload = provider._build_payload(
            [{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=100,
            response_format=rf,
        )
        assert payload["response_format"] == rf

        payload_without = provider._build_payload(
            [{"role": "user", "content": "hi"}],
            temperature=0.0,
            max_tokens=100,
        )
        assert "response_format" not in payload_without

    def test_structured_sync_supports_schema_and_response_format(self) -> None:
        provider = MockProvider(responses=['{"name": "Sam", "age": 41}'])
        result = executionkit.structured_sync(
            provider,
            "Extract user",
            schema=_User,
            schema_name="sync_user",
        )
        assert result.value == _User(name="Sam", age=41)
        assert result.metadata["response_format_sent"] is True
        assert result.metadata["schema_name"] == "sync_user"


# ---------------------------------------------------------------------------
# Schema reflection metadata caching
# ---------------------------------------------------------------------------


@dataclass
class _CachedMetricRow:
    name: str
    value: float
    tags: list[str] = field(default_factory=list)
    note: str | None = None
    computed: str = field(default="auto", init=False)


@dataclass
class _CachedMetricBatch:
    rows: list[_CachedMetricRow]
    pinned: tuple[_CachedMetricRow, ...] = ()


class _CachedRowTD(TypedDict, total=False):
    name: Required[str]
    score: NotRequired[float]
    address: _Address


class _CachedBatchTD(TypedDict):
    rows: list[_CachedRowTD]


class TestStructuredSchemaReflectionCaching:
    def test_dataclass_multi_row_hydration_reflects_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for cls in (_CachedMetricBatch, _CachedMetricRow):
            _json_schema._OBJECT_META_CACHE.pop(cls, None)

        hint_calls: list[type[Any]] = []
        field_calls: list[type[Any]] = []
        orig_hints = _json_schema._resolve_type_hints
        orig_fields = dataclasses.fields

        def _spy_hints(cls: type[Any]) -> dict[str, Any]:
            hint_calls.append(cls)
            return orig_hints(cls)

        def _spy_fields(class_or_instance: Any) -> tuple[dataclasses.Field[Any], ...]:
            if isinstance(class_or_instance, type):
                field_calls.append(class_or_instance)
            return orig_fields(class_or_instance)

        monkeypatch.setattr(_json_schema, "_resolve_type_hints", _spy_hints)
        monkeypatch.setattr(dataclasses, "fields", _spy_fields)

        resolved_first = schema_mod.resolve_schema(_CachedMetricBatch, strict=False)
        resolved_second = schema_mod.resolve_schema(_CachedMetricBatch, strict=False)

        payload = {
            "rows": [
                {"name": f"row-{i}", "value": float(i)}
                if i % 2 == 0
                else {
                    "name": f"row-{i}",
                    "value": float(i),
                    "tags": ["a"],
                    "note": "ok",
                }
                for i in range(25)
            ],
            "pinned": [{"name": "top", "value": 99.5}],
        }

        hydrated_one, err_one = resolved_first.validate_and_hydrate(payload)
        hydrated_two, err_two = resolved_second.validate_and_hydrate(payload)

        assert err_one is None
        assert err_two is None
        assert isinstance(hydrated_one, _CachedMetricBatch)
        assert hydrated_one == hydrated_two
        assert len(hydrated_one.rows) == 25
        assert hydrated_one.rows[0].tags == []
        assert hydrated_one.rows[0].tags is not hydrated_one.rows[2].tags
        assert hydrated_one.rows[0].computed == "auto"
        assert hydrated_one.pinned == (_CachedMetricRow(name="top", value=99.5),)

        assert hint_calls.count(_CachedMetricBatch) == 1
        assert hint_calls.count(_CachedMetricRow) == 1
        assert field_calls.count(_CachedMetricBatch) == 1
        assert field_calls.count(_CachedMetricRow) == 1

    def test_dataclass_init_false_rejected_as_unexpected_field(self) -> None:
        resolved = schema_mod.resolve_schema(_CachedMetricRow, strict=False)
        hydrated, err = resolved.validate_and_hydrate(
            {"name": "m1", "value": 1.0, "computed": "override"}
        )
        assert hydrated is None
        assert err is not None
        assert "unexpected field 'computed'" in err

    def test_typeddict_multi_row_hydration_reflects_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for cls in (_CachedBatchTD, _CachedRowTD, _Address):
            _json_schema._OBJECT_META_CACHE.pop(cls, None)

        hint_calls: list[type[Any]] = []
        req_calls: list[type[Any]] = []
        orig_hints = _json_schema._resolve_type_hints
        orig_req = _json_schema._typeddict_required_keys

        def _spy_hints(cls: type[Any]) -> dict[str, Any]:
            hint_calls.append(cls)
            return orig_hints(cls)

        def _spy_req(cls: type[Any], hints: Any) -> frozenset[str]:
            req_calls.append(cls)
            return orig_req(cls, hints)

        monkeypatch.setattr(_json_schema, "_resolve_type_hints", _spy_hints)
        monkeypatch.setattr(_json_schema, "_typeddict_required_keys", _spy_req)

        resolved_first = schema_mod.resolve_schema(_CachedBatchTD, strict=False)
        resolved_second = schema_mod.resolve_schema(_CachedBatchTD, strict=False)

        payload = {
            "rows": [
                {"name": f"td-{i}"}
                if i % 2 == 0
                else {
                    "name": f"td-{i}",
                    "score": float(i),
                    "address": {"city": "NYC", "zip_code": "10001"},
                }
                for i in range(25)
            ]
        }

        hydrated_one, err_one = resolved_first.validate_and_hydrate(payload)
        hydrated_two, err_two = resolved_second.validate_and_hydrate(payload)

        assert err_one is None
        assert err_two is None
        assert hydrated_one == hydrated_two
        assert len(hydrated_one["rows"]) == 25
        assert hydrated_one["rows"][1]["address"] == _Address(
            city="NYC", zip_code="10001"
        )

        assert hint_calls.count(_CachedBatchTD) == 1
        assert hint_calls.count(_CachedRowTD) == 1
        assert hint_calls.count(_Address) == 1
        assert req_calls.count(_CachedBatchTD) == 1
        assert req_calls.count(_CachedRowTD) == 1

        missing_val, missing_err = resolved_first.validate_and_hydrate(
            {"rows": [{"score": 1.0}]}
        )
        assert missing_val is None
        assert missing_err is not None
        assert "missing required field 'name'" in missing_err

        extra_val, extra_err = resolved_first.validate_and_hydrate(
            {"rows": [{"name": "ok", "extra": 1}]}
        )
        assert extra_val is None
        assert extra_err is not None
        assert "unexpected field 'extra'" in extra_err

    def test_cached_metadata_is_immutable_and_dynamic_classes_gc(self) -> None:
        meta = _json_schema._get_cached_object_meta(_CachedMetricRow)
        assert isinstance(meta.hints, types.MappingProxyType)
        assert isinstance(meta.allowed_keys, frozenset)
        assert isinstance(meta.required_keys, frozenset)
        assert isinstance(meta.init_fields, tuple)
        assert "computed" in meta.hints
        assert "computed" not in meta.allowed_keys
        with pytest.raises(TypeError):
            meta.hints["x"] = int  # type: ignore[index]

        def _make_and_resolve() -> weakref.ref[type[Any]]:
            dynamic_cls = dataclasses.make_dataclass(
                "_DynamicRow", [("x", int), ("y", str)]
            )
            resolved = schema_mod.resolve_schema(dynamic_cls)
            hydrated, err = resolved.validate_and_hydrate({"x": 1, "y": "a"})
            assert err is None
            assert hydrated.x == 1
            return weakref.ref(dynamic_cls)

        ref = _make_and_resolve()
        gc.collect()
        assert ref() is None

    def test_non_weakrefable_type_falls_back_without_caching(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _RejectWeakRefCache:
            def get(self, key: Any, default: Any = None) -> Any:
                raise TypeError(f"cannot create weak reference to {key!r}")

            def __setitem__(self, key: Any, value: Any) -> None:
                raise TypeError(f"cannot create weak reference to {key!r}")

        monkeypatch.setattr(_json_schema, "_OBJECT_META_CACHE", _RejectWeakRefCache())

        resolved = schema_mod.resolve_schema(_CachedMetricRow, strict=False)
        hydrated, err = resolved.validate_and_hydrate({"name": "fallback", "value": 2})
        assert err is None
        assert hydrated == _CachedMetricRow(name="fallback", value=2.0)
