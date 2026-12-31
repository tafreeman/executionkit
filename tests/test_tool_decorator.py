"""Tests for the @tool decorator and Tool.from_function() factory."""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import json
import threading
from collections.abc import Mapping, Sequence  # noqa: TC003
from types import MappingProxyType
from typing import Annotated, Any, Literal, NotRequired, Optional, Required, TypedDict

import pytest

from executionkit import (
    LLMResponse,
    MockProvider,
    Tool,
    ToolCall,
    react_loop,
    tool,
)
from executionkit._constants import DEFAULT_TOOL_TIMEOUT_SECONDS
from executionkit.patterns import _tool_dispatch

# ---------------------------------------------------------------------------
# Module-level helper types (resolvable under PEP 563 / future annotations)
# ---------------------------------------------------------------------------


class _Color(enum.Enum):
    RED = "red"
    GREEN = "green"


class _Priority(enum.IntEnum):
    LOW = 1
    HIGH = 2


class _MixedEnum(enum.Enum):
    TEXT = "auto"
    COUNT = 1


class _EmptyEnum(enum.Enum):
    pass


class _BadEnum(enum.Enum):
    OBJ = object()


@dataclasses.dataclass
class _Address:
    city: str
    zip_code: Annotated[str, "Postal code"] = "00000"
    _internal: str = dataclasses.field(default="hidden", init=False)


@dataclasses.dataclass
class _Person:
    name: str
    address: _Address
    tags: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _Node:
    value: int
    next_node: _Node | None = None


class _FilterDict(TypedDict):
    field: str
    limit: NotRequired[int]


class _PartialFilterDict(TypedDict, total=False):
    query: Required[str]
    offset: Annotated[int, "Pagination offset"]


class _RecursiveDict(TypedDict):
    name: str
    child: _RecursiveDict


class _CustomObject:
    def __init__(self, label: str) -> None:
        self.label = label

    def __str__(self) -> str:
        return f"Custom({self.label})"


@dataclasses.dataclass
class _UnserializableDataclass:
    payload: object


# ---------------------------------------------------------------------------
# Decorator forms & metadata overrides
# ---------------------------------------------------------------------------


class TestDecoratorFormsAndMetadata:
    def test_bare_decorator_returns_frozen_tool(self) -> None:
        @tool
        def greet(name: str) -> str:
            """Say hello to someone."""
            return f"Hello, {name}"

        assert isinstance(greet, Tool)
        assert greet.name == "greet"
        assert greet.description == "Say hello to someone."
        assert greet.timeout == DEFAULT_TOOL_TIMEOUT_SECONDS
        assert isinstance(greet.parameters, MappingProxyType)
        with pytest.raises(dataclasses.FrozenInstanceError):
            greet.name = "mutated"  # type: ignore[misc]

    def test_empty_parens_decorator(self) -> None:
        @tool()
        def ping() -> str:
            """Return pong."""
            return "pong"

        assert isinstance(ping, Tool)
        assert ping.name == "ping"
        assert ping.description == "Return pong."
        assert ping.parameters == {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }

    def test_parameterized_decorator_overrides(self) -> None:
        @tool(name="fetch_status", description="Check service health.", timeout=2.5)
        async def _internal_check(service: str) -> str:
            """Ignored docstring summary."""
            return f"{service}: ok"

        assert isinstance(_internal_check, Tool)
        assert _internal_check.name == "fetch_status"
        assert _internal_check.description == "Check service health."
        assert _internal_check.timeout == 2.5

    def test_from_function_matches_openai_to_schema(self) -> None:
        def add(a: int, b: int = 1) -> int:
            """Add two integers."""
            return a + b

        t = Tool.from_function(add, timeout=4.0)
        schema = t.to_schema()
        assert schema == {
            "type": "function",
            "function": {
                "name": "add",
                "description": "Add two integers.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "a": {"type": "integer"},
                        "b": {"type": "integer", "default": 1},
                    },
                    "required": ["a"],
                    "additionalProperties": False,
                },
            },
        }
        # Verify JSON serializability of the full schema.
        json.dumps(schema)

    def test_callable_object_with_explicit_name(self) -> None:
        class _Adder:
            def __call__(self, x: int, y: int) -> int:
                """Add x and y."""
                return x + y

        t = Tool.from_function(_Adder(), name="adder")
        assert t.name == "adder"
        assert t.description == "Add x and y."
        assert t.parameters["required"] == ["x", "y"]


# ---------------------------------------------------------------------------
# Type-to-JSON-Schema generation
# ---------------------------------------------------------------------------


class TestSchemaGeneration:
    def test_primitives_optional_and_defaults(self) -> None:
        @tool
        def sample(
            s: str,
            i: int,
            f: float,
            b: bool,
            n: None,
            opt_s: str = "hello",
            opt_i: int = 5,
            opt_b: bool = False,
            opt_enum: _Color = _Color.RED,
            opt_none: str | None = None,
            legacy_opt: Optional[int] = None,  # noqa: UP045
        ) -> str:
            """Primitive types test."""
            return s

        props = sample.parameters["properties"]
        assert props["s"] == {"type": "string"}
        assert props["i"] == {"type": "integer"}
        assert props["f"] == {"type": "number"}
        assert props["b"] == {"type": "boolean"}
        assert props["n"] == {"type": "null"}
        assert props["opt_s"] == {"type": "string", "default": "hello"}
        assert props["opt_i"] == {"type": "integer", "default": 5}
        assert props["opt_b"] == {"type": "boolean", "default": False}
        assert props["opt_enum"] == {
            "enum": ["red", "green"],
            "type": "string",
            "default": "red",
        }
        assert props["opt_none"] == {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "default": None,
        }
        assert props["legacy_opt"] == {
            "anyOf": [{"type": "integer"}, {"type": "null"}],
            "default": None,
        }
        assert sample.parameters["required"] == ["s", "i", "f", "b", "n"]
        assert sample.parameters["additionalProperties"] is False

    def test_non_json_serializable_default_is_omitted(self) -> None:
        sentinel: Any = object()

        @tool
        def with_sentinel(name: str = sentinel, ratio: float = float("nan")) -> str:
            """Function with non-JSON defaults."""
            return str(name)

        props = with_sentinel.parameters["properties"]
        assert props["name"] == {"type": "string"}
        assert "default" not in props["name"]
        assert props["ratio"] == {"type": "number"}
        assert "default" not in props["ratio"]
        assert with_sentinel.parameters["required"] == []

    def test_collections_and_mappings(self) -> None:
        @tool
        def collect(
            items: list[str],
            seq: Sequence[int],
            tup: tuple[float, ...],
            any_list: list[Any],
            any_tup: tuple[Any, ...],
            scores: dict[str, float],
            meta: Mapping[str, Any],
        ) -> str:
            """Collection types test."""
            return "ok"

        props = collect.parameters["properties"]
        assert props["items"] == {"type": "array", "items": {"type": "string"}}
        assert props["seq"] == {"type": "array", "items": {"type": "integer"}}
        assert props["tup"] == {"type": "array", "items": {"type": "number"}}
        assert props["any_list"] == {"type": "array"}
        assert props["any_tup"] == {"type": "array"}
        assert props["scores"] == {
            "type": "object",
            "additionalProperties": {"type": "number"},
        }
        assert props["meta"] == {"type": "object"}

    def test_literal_and_enum_schemas(self) -> None:
        @tool
        def classify(
            mode: Literal["fast", "accurate"],
            mixed: Literal["auto", 1, True, None],
            color: _Color,
            priority: _Priority,
            mixed_enum: _MixedEnum,
        ) -> str:
            """Literal and Enum test."""
            return mode

        props = classify.parameters["properties"]
        assert props["mode"] == {"enum": ["fast", "accurate"], "type": "string"}
        assert props["mixed"] == {"enum": ["auto", 1, True, None]}
        assert props["color"] == {"enum": ["red", "green"], "type": "string"}
        assert props["priority"] == {"enum": [1, 2], "type": "integer"}
        assert props["mixed_enum"] == {"enum": ["auto", 1]}

    def test_annotated_metadata_and_precedence(self) -> None:
        @tool
        def search(
            query: Annotated[str, "Annotated query description"],
            limit: Annotated[int, 10, "Max items to return"] = 5,
            offset: Annotated[int, "   "] = 0,
        ) -> str:
            """Search records.

            Args:
                query: Docstring query description (overridden by Annotated).
                offset: Docstring offset description.
            """
            return query

        props = search.parameters["properties"]
        assert props["query"] == {
            "type": "string",
            "description": "Annotated query description",
        }
        assert props["limit"] == {
            "type": "integer",
            "description": "Max items to return",
            "default": 5,
        }
        assert props["offset"] == {
            "type": "integer",
            "description": "Docstring offset description.",
            "default": 0,
        }

    def test_dataclass_and_typeddict_schemas(self) -> None:
        @tool
        def upsert(
            person: _Person,
            flt: _FilterDict,
            partial: _PartialFilterDict,
        ) -> str:
            """Upsert a person with filters."""
            return "ok"

        props = upsert.parameters["properties"]
        assert props["person"] == {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "address": {
                    "type": "object",
                    "properties": {
                        "city": {"type": "string"},
                        "zip_code": {
                            "type": "string",
                            "description": "Postal code",
                            "default": "00000",
                        },
                    },
                    "required": ["city"],
                    "additionalProperties": False,
                },
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["name", "address"],
            "additionalProperties": False,
        }
        assert props["flt"] == {
            "type": "object",
            "properties": {
                "field": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["field"],
            "additionalProperties": False,
        }
        assert props["partial"] == {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "offset": {"type": "integer", "description": "Pagination offset"},
            },
            "required": ["query"],
            "additionalProperties": False,
        }


# ---------------------------------------------------------------------------
# Docstring parsing
# ---------------------------------------------------------------------------


class TestDocstringParsing:
    def test_google_style_docstring(self) -> None:
        @tool
        def get_weather(city: str, units: str = "celsius") -> str:
            """Get the current weather
            for a given city.

            Args:
                city: City name such as London.
                units (str, optional): Temperature scale,
                    either celsius or fahrenheit.

            Returns:
                Weather report string.
            """
            return f"{city} ({units})"

        assert get_weather.description == "Get the current weather for a given city."
        props = get_weather.parameters["properties"]
        assert props["city"]["description"] == "City name such as London."
        assert (
            props["units"]["description"]
            == "Temperature scale, either celsius or fahrenheit."
        )

    def test_numpy_style_docstring(self) -> None:
        @tool
        def fetch_metrics(service: str, window: int = 60) -> str:
            """Fetch service latency metrics.

            Parameters
            ----------
            service : str
                Name of the target service.
            window : int, optional
                Lookback window in seconds,
                defaulting to one minute.

            Returns
            -------
            str
                Formatted metrics summary.
            """
            return f"{service}:{window}"

        assert fetch_metrics.description == "Fetch service latency metrics."
        props = fetch_metrics.parameters["properties"]
        assert props["service"]["description"] == "Name of the target service."
        assert (
            props["window"]["description"]
            == "Lookback window in seconds, defaulting to one minute."
        )


# ---------------------------------------------------------------------------
# Execution & return value coercion
# ---------------------------------------------------------------------------


class TestExecutionAndCoercion:
    async def test_sync_function_runs_off_event_loop_thread(self) -> None:
        main_thread_id = threading.get_ident()
        observed_thread_ids: list[int] = []

        @tool
        def get_weather(city: str, units: str = "celsius") -> dict[str, str]:
            """Return weather info."""
            observed_thread_ids.append(threading.get_ident())
            return {"city": city, "units": units, "temp": "18"}

        raw = await get_weather.execute(city="London")
        assert observed_thread_ids and observed_thread_ids[0] != main_thread_id
        assert json.loads(raw) == {"city": "London", "units": "celsius", "temp": "18"}

    async def test_async_function_runs_directly_on_event_loop(self) -> None:
        main_thread_id = threading.get_ident()
        observed_thread_ids: list[int] = []

        @tool(name="check_health", timeout=2.0)
        async def _health(service: str) -> str:
            """Check service health."""
            await asyncio.sleep(0)
            observed_thread_ids.append(threading.get_ident())
            return f"{service}: healthy"

        raw = await _health.execute(service="billing")
        assert observed_thread_ids == [main_thread_id]
        assert raw == "billing: healthy"

    async def test_async_callable_object_runs_directly(self) -> None:
        main_thread_id = threading.get_ident()
        observed: list[int] = []

        class _AsyncEcho:
            async def __call__(self, text: str) -> str:
                """Echo text."""
                observed.append(threading.get_ident())
                return text

        t = Tool.from_function(_AsyncEcho(), name="echo")
        assert await t.execute(text="hi") == "hi"
        assert observed == [main_thread_id]

    async def test_json_arguments_arrive_as_the_declared_types(self) -> None:
        received: dict[str, Any] = {}

        @tool
        def register(
            person: _Person,
            color: _Color,
            backup: _Color | None,
            palette: tuple[_Color, ...],
            homes: dict[str, _Address],
            flt: _FilterDict,
            label: int | str,
        ) -> str:
            """Record the converted arguments."""
            received.update(locals())
            return person.address.city

        out = await register.execute(
            person={"name": "Ada", "address": {"city": "Paris"}},
            color="red",
            backup=None,
            palette=["green"],
            homes={"main": {"city": "Rome"}},
            flt={"field": "name"},
            label="x",
        )

        assert out == "Paris"
        assert received["person"] == _Person(name="Ada", address=_Address("Paris"))
        assert received["color"] is _Color.RED
        assert received["backup"] is None
        assert received["palette"] == (_Color.GREEN,)
        assert received["homes"] == {"main": _Address("Rome")}
        assert received["flt"] == {"field": "name"}
        assert received["label"] == "x"

    @pytest.mark.parametrize(
        ("person", "color"),
        [
            ({"name": "Ada"}, "red"),
            ({"name": "Ada", "address": {"town": "Paris"}}, "red"),
            ({"name": "Ada", "address": "Paris"}, "red"),
            ({"name": "Ada", "address": {"city": "Paris"}}, "blue"),
        ],
    )
    async def test_arguments_that_do_not_fit_the_type_never_reach_the_function(
        self, person: Any, color: str
    ) -> None:
        calls: list[str] = []

        @tool
        def register(person: _Person, color: _Color) -> str:
            """Record a call."""
            calls.append(person.name)
            return "ok"

        with pytest.raises((TypeError, ValueError)):
            await register.execute(person=person, color=color)
        assert calls == []

    @pytest.mark.parametrize(
        ("returned", "expected"),
        [
            ("plain text", "plain text"),
            ({"a": 1, "b": "two"}, '{"a": 1, "b": "two"}'),
            ([1, 2, 3], "[1, 2, 3]"),
            (42, "42"),
            (3.5, "3.5"),
            (True, "true"),
            (None, "null"),
            (
                _Address(city="Paris", zip_code="75001"),
                '{"city": "Paris", "zip_code": "75001", "_internal": "hidden"}',
            ),
            (
                [_Address(city="Rome")],
                '[{"city": "Rome", "zip_code": "00000", "_internal": "hidden"}]',
            ),
            (_CustomObject("widget"), "Custom(widget)"),
        ],
    )
    async def test_return_value_coercion(self, returned: Any, expected: str) -> None:
        @tool(description="Return a test value.")
        def produce() -> Any:
            return returned

        assert await produce.execute() == expected

    async def test_non_json_serializable_container_and_dataclass_fallback_to_str(
        self,
    ) -> None:
        obj = _CustomObject("x")

        @tool(description="Return unserializable dict.")
        def bad_dict() -> dict[str, Any]:
            return {"item": obj}

        @tool(description="Return unserializable dataclass.")
        def bad_dc() -> _UnserializableDataclass:
            return _UnserializableDataclass(payload=obj)

        dict_out = await bad_dict.execute()
        assert "item" in dict_out
        dc_out = await bad_dc.execute()
        assert "_UnserializableDataclass" in dc_out

    async def test_execute_reuses_cached_class_metadata_without_get_type_hints(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from executionkit import _json_schema, _tool_schema

        @tool
        async def batch_upsert(
            people: list[_Person],
            filters: list[_FilterDict],
            partials: list[_PartialFilterDict],
            either: _Person | _FilterDict,
        ) -> str:
            """Upsert nested dataclasses and TypedDicts."""
            return (
                f"{len(people)}:{len(filters)}:{len(partials)}:{type(either).__name__}"
            )

        calls: list[Any] = []
        original_get_type_hints = _json_schema.get_type_hints

        def _spy_get_type_hints(*args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append((args, kwargs))
            return original_get_type_hints(*args, **kwargs)

        monkeypatch.setattr(_json_schema, "get_type_hints", _spy_get_type_hints)
        monkeypatch.setattr(_tool_schema, "get_type_hints", _spy_get_type_hints)

        for idx in range(5):
            out = await batch_upsert.execute(
                people=[
                    {"name": f"Ada-{idx}", "address": {"city": "Paris"}},
                    {
                        "name": f"Grace-{idx}",
                        "address": {"city": "New York", "zip_code": "10001"},
                        "tags": ["compiler"],
                    },
                ],
                filters=[{"field": "city"}, {"field": "name", "limit": idx}],
                partials=[{"query": "ada"}, {"query": "grace", "offset": idx}],
                either={"field": "tag"}
                if idx % 2 == 0
                else {
                    "name": "Linus",
                    "address": {"city": "Helsinki"},
                },
            )
            expected_type = "dict" if idx % 2 == 0 else "_Person"
            assert out == f"2:2:2:{expected_type}"

        assert calls == []

        with pytest.raises(TypeError, match="Unexpected fields for '_Address'"):
            await batch_upsert.execute(
                people=[{"name": "Ada", "address": {"city": "Paris", "extra": 1}}],
                filters=[],
                partials=[],
                either={"field": "x"},
            )

        with pytest.raises(TypeError, match="Missing fields for '_FilterDict'"):
            await batch_upsert.execute(
                people=[],
                filters=[{"limit": 10}],
                partials=[],
                either={"field": "x"},
            )

        with pytest.raises(TypeError, match="Missing fields for '_PartialFilterDict'"):
            await batch_upsert.execute(
                people=[],
                filters=[],
                partials=[{"offset": 5}],
                either={"field": "x"},
            )

        assert calls == []

    def test_convert_argument_fallback_without_object_meta(self) -> None:
        from executionkit import _tool_schema

        person = _tool_schema._convert_argument(
            _Person, {"name": "Ada", "address": {"city": "Paris"}}
        )
        assert person == _Person(name="Ada", address=_Address(city="Paris"))

        flt = _tool_schema._convert_argument(_FilterDict, {"field": "city"})
        assert flt == {"field": "city"}

        with pytest.raises(TypeError, match="Missing fields for '_FilterDict'"):
            _tool_schema._convert_argument(_FilterDict, {"limit": 5})

        with pytest.raises(TypeError, match="Unexpected fields for '_Address'"):
            _tool_schema._convert_object(_Address, {"city": "Paris", "extra": 1})

    def test_shared_non_recursive_dataclass_and_typeddict_reuse_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from executionkit import _json_schema

        seen_classes: list[Any] = []
        original_get_type_hints = _json_schema.get_type_hints

        def _spy_get_type_hints(obj: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
            seen_classes.append(obj)
            return original_get_type_hints(obj, *args, **kwargs)

        monkeypatch.setattr(_json_schema, "get_type_hints", _spy_get_type_hints)

        @tool
        def compare(
            home: _Address,
            work: _Address,
            primary: _FilterDict,
            secondary: _FilterDict,
        ) -> str:
            """Compare two addresses and two filters."""
            return f"{home.city}:{work.city}:{primary['field']}:{secondary['field']}"

        assert seen_classes.count(_Address) == 1
        assert seen_classes.count(_FilterDict) == 1
        assert (
            compare.parameters["properties"]["home"]
            == compare.parameters["properties"]["work"]
        )
        assert (
            compare.parameters["properties"]["primary"]
            == compare.parameters["properties"]["secondary"]
        )


# ---------------------------------------------------------------------------
# Error handling on unsupported signatures / types / metadata
# ---------------------------------------------------------------------------


class TestValidationErrors:
    def test_non_callable_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="Expected a callable"):
            Tool.from_function("not_callable")  # type: ignore[arg-type]

    def test_var_positional_rejected(self) -> None:
        with pytest.raises(TypeError, match=r"\*args"):

            @tool
            def bad(*args: str) -> str:
                """Has varargs."""
                return ",".join(args)

    def test_var_keyword_rejected(self) -> None:
        with pytest.raises(TypeError, match=r"\*\*kwargs"):

            @tool
            def bad(**kwargs: str) -> str:
                """Has kwargs."""
                return str(kwargs)

    def test_positional_only_rejected(self) -> None:
        with pytest.raises(TypeError, match="positional-only"):

            @tool
            def bad(x: str, /) -> str:
                """Has positional-only param."""
                return x

    def test_missing_parameter_annotation_rejected(self) -> None:
        with pytest.raises(TypeError, match="missing a type annotation"):

            @tool
            def bad(x) -> str:  # type: ignore[no-untyped-def]
                """Missing type hint."""
                return str(x)

    def test_unresolvable_forward_reference_rejected(self) -> None:
        with pytest.raises(TypeError, match="Could not resolve type annotations"):

            @tool
            def bad(x: DoesNotExistType) -> str:  # type: ignore[name-defined]  # noqa: F821
                """Unresolvable forward reference."""
                return str(x)

    def test_empty_description_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-empty description"):

            @tool
            def no_doc(x: str) -> str:
                return x

    def test_blank_override_description_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-empty description"):

            @tool(description="   ")
            def with_doc(x: str) -> str:
                """Has a docstring."""
                return x

    def test_unnamed_lambda_rejected_without_name_override(self) -> None:
        fn = lambda x: x  # noqa: E731
        fn.__annotations__ = {"x": str}
        with pytest.raises(ValueError, match="non-empty string"):
            Tool.from_function(fn, description="A lambda.")

    def test_blank_name_override_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-empty string"):

            @tool(name="  ")
            def valid(x: str) -> str:
                """Valid doc."""
                return x

    @pytest.mark.parametrize(
        "annotation",
        [
            Any,
            object,
            set[str],
            bytes,
            list,
            dict,
            dict[int, str],
            tuple[str, int],
            _CustomObject,
            _BadEnum,
        ],
    )
    def test_unsupported_parameter_type_raises_type_error(
        self, annotation: Any
    ) -> None:
        def fn(x: Any) -> str:
            """Test function."""
            return str(x)

        fn.__annotations__ = {"x": annotation, "return": str}
        with pytest.raises(TypeError):
            Tool.from_function(fn)

    def test_empty_enum_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="at least one value"):

            @tool
            def bad(e: _EmptyEnum) -> str:
                """Empty enum."""
                return str(e)

    def test_recursive_dataclass_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Recursive dataclass"):

            @tool
            def bad(node: _Node) -> str:
                """Recursive dataclass."""
                return str(node)

    def test_recursive_typeddict_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Recursive TypedDict"):

            @tool
            def bad(node: _RecursiveDict) -> str:
                """Recursive TypedDict."""
                return str(node)


# ---------------------------------------------------------------------------
# End-to-end react_loop() integration
# ---------------------------------------------------------------------------


class TestReactLoopIntegration:
    async def test_sync_decorated_tool_in_react_loop(self) -> None:
        main_thread_id = threading.get_ident()
        worker_threads: list[int] = []

        @tool
        def get_weather(city: str, units: str = "celsius") -> dict[str, str]:
            """Get weather for a city.

            Args:
                city: Name of the city.
                units: Temperature units.
            """
            worker_threads.append(threading.get_ident())
            return {"city": city, "units": units, "temp": "18"}

        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=(
                        ToolCall(
                            id="call_1",
                            name="get_weather",
                            arguments={"city": "London"},
                        ),
                    ),
                    usage=MappingProxyType(
                        {"prompt_tokens": 10, "completion_tokens": 5}
                    ),
                ),
                LLMResponse(
                    content="It is 18 celsius in London.",
                    finish_reason="stop",
                    tool_calls=(),
                    usage=MappingProxyType(
                        {"prompt_tokens": 20, "completion_tokens": 10}
                    ),
                ),
            ]
        )

        result = await react_loop(
            provider,
            "What is the weather in London?",
            tools=[get_weather],
            max_rounds=3,
        )

        assert result.value == "It is 18 celsius in London."
        assert result.metadata["tool_calls_made"] == 1
        assert worker_threads and worker_threads[0] != main_thread_id
        tool_messages = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert len(tool_messages) == 1
        assert json.loads(tool_messages[0]["content"]) == {
            "city": "London",
            "units": "celsius",
            "temp": "18",
        }

    async def test_async_decorated_tool_with_overrides_in_react_loop(self) -> None:
        @tool(name="fetch_status", description="Check service health.", timeout=2.0)
        async def _status(service: str) -> str:
            await asyncio.sleep(0)
            return f"{service}: operational"

        provider = MockProvider(
            responses=[
                LLMResponse(
                    content="",
                    finish_reason="tool_calls",
                    tool_calls=(
                        ToolCall(
                            id="call_1",
                            name="fetch_status",
                            arguments={"service": "billing"},
                        ),
                    ),
                    usage=MappingProxyType(
                        {"prompt_tokens": 10, "completion_tokens": 5}
                    ),
                ),
                LLMResponse(
                    content="Billing is operational.",
                    finish_reason="stop",
                    tool_calls=(),
                    usage=MappingProxyType(
                        {"prompt_tokens": 20, "completion_tokens": 8}
                    ),
                ),
            ]
        )

        result = await react_loop(
            provider,
            "Check billing.",
            tools=[_status],
            max_rounds=3,
        )

        assert result.value == "Billing is operational."
        assert result.metadata["tool_calls_made"] == 1
        tool_messages = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert tool_messages[0]["content"] == "billing: operational"

    async def test_tier_b_schema_fails_closed_without_jsonschema(self) -> None:
        @tool
        def pick_color(color: Literal["red", "green"]) -> str:
            """Pick a color."""
            return color

        err = _tool_dispatch.validate_tool_arguments(
            pick_color.parameters,
            {"color": "red"},
            jsonschema_available=lambda: False,
        )
        assert err is not None
        assert "executionkit[jsonschema]" in err
