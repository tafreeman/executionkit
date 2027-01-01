"""Tests for typed RunContext dependency injection across tools and ReAct loops."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Annotated, Any, Optional

import pytest

from executionkit import (
    ApprovalDecision,
    ApprovalGate,
    ApprovalRequest,
    Kit,
    LLMResponse,
    MockProvider,
    RunContext,
    Tool,
    ToolCall,
    ToolResultEvent,
    TraceEvent,
    react_loop,
    react_loop_sync,
    stream_react_loop,
    tool,
)

# ---------------------------------------------------------------------------
# Module-level dependency types (resolvable under PEP 563 / future annotations)
# ---------------------------------------------------------------------------


class _FakeDB:
    """Non-JSON-serializable runtime dependency representing a DB session."""

    def __init__(
        self, records: dict[str, str], *, dsn: str = "internal-db-handle"
    ) -> None:
        self._records = records
        self._dsn = dsn

    def get(self, key: str) -> str:
        return self._records.get(key, "not-found")


@dataclasses.dataclass(frozen=True)
class _AppDeps:
    db: _FakeDB
    user_id: str


_DEFAULT_CTX = RunContext(
    deps=_AppDeps(db=_FakeDB({"ord-0": "default"}), user_id="anon")
)


class _CallableContextTool:
    """Callable object tool accepting RunContext."""

    def __call__(self, ctx: RunContext[_AppDeps], key: str) -> str:
        """Look up a key from the injected DB."""
        return f"{ctx.deps.user_id}:{ctx.deps.db.get(key)}"


# ---------------------------------------------------------------------------
# RunContext & Tool metadata
# ---------------------------------------------------------------------------


class TestRunContextType:
    def test_run_context_is_frozen_and_slotted(self) -> None:
        deps = _AppDeps(db=_FakeDB({}), user_id="u1")
        ctx = RunContext(
            deps=deps, round_num=2, tool_call_id="call-7", tool_name="fetch"
        )
        assert ctx.deps is deps
        assert ctx.round_num == 2
        assert ctx.tool_call_id == "call-7"
        assert ctx.tool_name == "fetch"
        assert not hasattr(ctx, "__dict__")
        with pytest.raises(dataclasses.FrozenInstanceError):
            ctx.round_num = 3  # type: ignore[misc]

    def test_run_context_defaults(self) -> None:
        ctx = RunContext(deps="hello")
        assert ctx.deps == "hello"
        assert ctx.round_num == 1
        assert ctx.tool_call_id == ""
        assert ctx.tool_name == ""

    def test_manual_tool_backwards_compatibility(self) -> None:
        async def _exec(x: int) -> str:
            return str(x)

        manual = Tool(
            name="manual",
            description="Manually built tool.",
            parameters={
                "type": "object",
                "properties": {"x": {"type": "integer"}},
                "required": ["x"],
            },
            execute=_exec,
        )
        assert manual.context_param is None
        assert manual.context_required is False

    def test_manual_tool_rejects_context_required_without_param(self) -> None:
        async def _exec() -> str:
            return "ok"

        with pytest.raises(ValueError, match="context_param"):
            Tool(
                name="bad",
                description="Invalid metadata.",
                parameters={"type": "object", "properties": {}},
                execute=_exec,
                context_required=True,
            )


# ---------------------------------------------------------------------------
# Schema generation and registration
# ---------------------------------------------------------------------------


class TestToolSchemaWithRunContext:
    def test_sync_tool_with_typed_run_context_omits_ctx_from_schema(self) -> None:
        @tool
        def lookup_order(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Look up an order for the current user."""
            return f"{ctx.deps.user_id}:{ctx.deps.db.get(order_id)}"

        assert lookup_order.context_param == "ctx"
        assert lookup_order.context_required is True
        assert "ctx" not in lookup_order.parameters["properties"]
        assert "ctx" not in lookup_order.parameters["required"]
        assert list(lookup_order.parameters["properties"]) == ["order_id"]
        assert lookup_order.parameters["required"] == ["order_id"]

    def test_async_tool_with_typed_run_context(self) -> None:
        @tool
        async def async_lookup(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Async lookup."""
            return f"{ctx.deps.user_id}:{ctx.deps.db.get(order_id)}"

        assert async_lookup.context_param == "ctx"
        assert async_lookup.context_required is True
        assert "ctx" not in async_lookup.parameters["properties"]
        assert async_lookup.parameters["required"] == ["order_id"]

    def test_bare_run_context_annotation(self) -> None:
        @tool
        def inspect_ctx(context: RunContext[Any], item: str) -> str:
            """Inspect context."""
            return f"{context.tool_name}:{item}"

        assert inspect_ctx.context_param == "context"
        assert inspect_ctx.context_required is True
        assert "context" not in inspect_ctx.parameters["properties"]

    def test_unparameterized_run_context_annotation(self) -> None:
        @tool
        def bare_ctx(ctx: RunContext, item: str) -> str:  # type: ignore[type-arg]
            """Bare RunContext."""
            return f"{ctx.deps}:{item}"

        assert bare_ctx.context_param == "ctx"
        assert bare_ctx.context_required is True
        assert "ctx" not in bare_ctx.parameters["properties"]

    def test_annotated_run_context_wrapper(self) -> None:
        @tool
        def annotated_tool(
            ctx: Annotated[RunContext[_AppDeps], "Injected runtime context"],
            order_id: str,
        ) -> str:
            """Lookup with Annotated RunContext."""
            return ctx.deps.db.get(order_id)

        assert annotated_tool.context_param == "ctx"
        assert annotated_tool.context_required is True
        assert "ctx" not in annotated_tool.parameters["properties"]
        assert annotated_tool.parameters["required"] == ["order_id"]

    def test_optional_run_context_with_default(self) -> None:
        @tool
        def optional_ctx(
            order_id: str,
            ctx: Optional[RunContext[_AppDeps]] = None,  # noqa: UP045
        ) -> str:
            """Optional RunContext with None default."""
            if ctx is None:
                return f"none:{order_id}"
            return f"{ctx.deps.user_id}:{order_id}"

        assert optional_ctx.context_param == "ctx"
        assert optional_ctx.context_required is False
        assert "ctx" not in optional_ctx.parameters["properties"]
        assert optional_ctx.parameters["required"] == ["order_id"]

    def test_non_first_and_keyword_only_run_context(self) -> None:
        @tool
        def kw_only(order_id: str, *, run_ctx: RunContext[_AppDeps]) -> str:
            """Keyword-only RunContext."""
            return f"{run_ctx.deps.user_id}:{order_id}"

        assert kw_only.context_param == "run_ctx"
        assert kw_only.context_required is True
        assert list(kw_only.parameters["properties"]) == ["order_id"]

    def test_context_only_tool_has_empty_properties(self) -> None:
        @tool
        def whoami(ctx: RunContext[_AppDeps]) -> str:
            """Return current user ID."""
            return ctx.deps.user_id

        assert whoami.context_param == "ctx"
        assert whoami.context_required is True
        assert whoami.parameters["properties"] == {}
        assert whoami.parameters["required"] == []

    def test_callable_object_with_run_context(self) -> None:
        t = Tool.from_function(_CallableContextTool(), name="callable_ctx")
        assert t.context_param == "ctx"
        assert t.context_required is True
        assert list(t.parameters["properties"]) == ["key"]

    def test_multiple_run_context_parameters_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="multiple RunContext"):

            @tool
            def bad_tool(
                first: RunContext[_AppDeps],
                second: RunContext[_AppDeps],
                order_id: str,
            ) -> str:
                """Declares two RunContext params."""
                return f"{first.deps.user_id}:{second.deps.user_id}:{order_id}"

    def test_union_with_non_none_type_is_rejected(self) -> None:
        with pytest.raises(TypeError):

            @tool
            def bad_union(ctx: RunContext[_AppDeps] | str) -> str:
                """Invalid union."""
                return str(ctx)


# ---------------------------------------------------------------------------
# ReAct loop, streaming, sync wrapper, and Kit integration
# ---------------------------------------------------------------------------


class TestReActLoopRunContext:
    async def test_react_loop_injects_run_context_across_multiple_rounds(self) -> None:
        seen: list[RunContext[_AppDeps]] = []

        @tool
        async def lookup_order(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Look up an order."""
            seen.append(ctx)
            return f"{ctx.deps.user_id}:{ctx.deps.db.get(order_id)}:r{ctx.round_num}"

        @tool
        def format_label(text: str) -> str:
            """Plain tool without RunContext."""
            return text.upper()

        async def _manual_exec(code: str) -> str:
            return f"manual:{code}"

        manual_tool = Tool(
            name="manual_tool",
            description="Manually constructed tool.",
            parameters={
                "type": "object",
                "properties": {"code": {"type": "string"}},
                "required": ["code"],
            },
            execute=_manual_exec,
        )

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="call-r1-a",
                            name="lookup_order",
                            arguments={"order_id": "ord-1"},
                        ),
                        ToolCall(
                            id="call-r1-b",
                            name="format_label",
                            arguments={"text": "ok"},
                        ),
                        ToolCall(
                            id="call-r1-c",
                            name="manual_tool",
                            arguments={"code": "42"},
                        ),
                    ),
                ),
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="call-r2-a",
                            name="lookup_order",
                            arguments={"order_id": "ord-2"},
                        ),
                    ),
                ),
                LLMResponse(content="All orders checked."),
            ]
        )
        deps = _AppDeps(
            db=_FakeDB({"ord-1": "shipped", "ord-2": "delivered"}), user_id="alice"
        )

        result = await react_loop(
            provider,
            "Check orders",
            [lookup_order, format_label, manual_tool],
            deps=deps,
        )

        assert result.value == "All orders checked."
        assert len(seen) == 2
        assert seen[0] == RunContext(
            deps=deps, round_num=1, tool_call_id="call-r1-a", tool_name="lookup_order"
        )
        assert seen[1] == RunContext(
            deps=deps, round_num=2, tool_call_id="call-r2-a", tool_name="lookup_order"
        )
        assert seen[0] is not seen[1]

        # Verify tool observations in transcript
        tool_msgs = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert [m["content"] for m in tool_msgs] == [
            "alice:shipped:r1",
            "OK",
            "manual:42",
            "alice:delivered:r2",
        ]

    async def test_sync_tool_with_run_context_runs_in_thread(self) -> None:
        @tool
        def sync_lookup(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Synchronous tool with RunContext."""
            return f"{ctx.deps.user_id}={ctx.deps.db.get(order_id)}({ctx.tool_call_id})"

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="call-sync",
                            name="sync_lookup",
                            arguments={"order_id": "ord-9"},
                        ),
                    ),
                ),
                LLMResponse(content="Done"),
            ]
        )
        deps = _AppDeps(db=_FakeDB({"ord-9": "pending"}), user_id="bob")
        result = await react_loop(provider, "Check", [sync_lookup], deps=deps)
        tool_msgs = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert tool_msgs[0]["content"] == "bob=pending(call-sync)"

    def test_react_loop_sync_forwards_deps(self) -> None:
        @tool
        def whoami(ctx: RunContext[_AppDeps]) -> str:
            """Return current user."""
            return ctx.deps.user_id

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(ToolCall(id="c1", name="whoami", arguments={}),),
                ),
                LLMResponse(content="You are carol."),
            ]
        )
        deps = _AppDeps(db=_FakeDB({}), user_id="carol")
        result = react_loop_sync(provider, "Who am I?", [whoami], deps=deps)
        assert result.value == "You are carol."
        tool_msgs = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert tool_msgs[0]["content"] == "carol"

    async def test_stream_react_loop_injects_run_context(self) -> None:
        captured: list[RunContext[_AppDeps]] = []

        @tool
        async def fetch(ctx: RunContext[_AppDeps], key: str) -> str:
            """Fetch value from DB."""
            captured.append(ctx)
            return f"{ctx.deps.user_id}:{ctx.deps.db.get(key)}"

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(id="s-call-1", name="fetch", arguments={"key": "k1"}),
                    ),
                ),
                LLMResponse(content="Final streamed answer"),
            ]
        )
        deps = _AppDeps(db=_FakeDB({"k1": "v1"}), user_id="dave")
        stream_result = await stream_react_loop(
            provider, "Fetch k1", [fetch], deps=deps
        )
        events = [event async for event in stream_result.event_stream]

        tool_results = [e for e in events if isinstance(e, ToolResultEvent)]
        assert len(tool_results) == 1
        assert tool_results[0].content == "dave:v1"
        assert captured == [
            RunContext(
                deps=deps, round_num=1, tool_call_id="s-call-1", tool_name="fetch"
            )
        ]

    async def test_kit_react_turn_and_stream_react_loop_forward_deps(self) -> None:
        @tool
        def whoami(ctx: RunContext[_AppDeps]) -> str:
            """Return current user."""
            return ctx.deps.user_id

        deps_a = _AppDeps(db=_FakeDB({}), user_id="user-a")
        deps_b = _AppDeps(db=_FakeDB({}), user_id="user-b")

        provider = MockProvider(
            [
                # Kit.react
                LLMResponse(
                    content="",
                    tool_calls=(ToolCall(id="k1", name="whoami", arguments={}),),
                ),
                LLMResponse(content="react done"),
                # Kit.turn
                LLMResponse(
                    content="",
                    tool_calls=(ToolCall(id="k2", name="whoami", arguments={}),),
                ),
                LLMResponse(content="turn done"),
                # Kit.stream_react_loop
                LLMResponse(
                    content="",
                    tool_calls=(ToolCall(id="k3", name="whoami", arguments={}),),
                ),
                LLMResponse(content="stream done"),
            ]
        )
        kit = Kit(provider)

        r1 = await kit.react("Hi", [whoami], deps=deps_a)
        assert r1.value == "react done"
        assert any(
            m["role"] == "tool" and m["content"] == "user-a"
            for m in r1.metadata["messages"]
        )

        r2 = await kit.turn("Next", [whoami], deps=deps_b)
        assert r2.value == "turn done"
        assert any(
            m["role"] == "tool" and m["content"] == "user-b"
            for m in r2.metadata["messages"]
        )

        sr = await kit.stream_react_loop("Stream", [whoami], deps=deps_a)
        events = [e async for e in sr.event_stream]
        tool_events = [e for e in events if isinstance(e, ToolResultEvent)]
        assert len(tool_events) == 1
        assert tool_events[0].content == "user-a"


# ---------------------------------------------------------------------------
# Fail-fast validation, defaults, and explicit deps=None
# ---------------------------------------------------------------------------


class TestMissingAndOptionalDeps:
    async def test_react_loop_fails_fast_when_required_deps_omitted(self) -> None:
        @tool
        def lookup_order(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Look up an order."""
            return ctx.deps.db.get(order_id)

        provider = MockProvider([LLMResponse(content="should never be called")])

        with pytest.raises(ValueError, match="lookup_order"):
            await react_loop(provider, "Check", [lookup_order])

        assert provider.call_count == 0

    async def test_stream_react_loop_fails_fast_before_provider_call(self) -> None:
        @tool
        def lookup_order(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Look up an order."""
            return ctx.deps.db.get(order_id)

        provider = MockProvider([LLMResponse(content="should never be called")])

        with pytest.raises(ValueError, match="lookup_order"):
            await stream_react_loop(provider, "Check", [lookup_order])

        assert provider.call_count == 0

    async def test_explicit_deps_none_is_accepted_for_required_context(self) -> None:
        @tool
        def accepts_none(ctx: RunContext[None]) -> str:
            """Accepts None as deps."""
            return f"deps={ctx.deps!r},round={ctx.round_num}"

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(ToolCall(id="n1", name="accepts_none", arguments={}),),
                ),
                LLMResponse(content="ok"),
            ]
        )

        result = await react_loop(provider, "Run", [accepts_none], deps=None)
        tool_msgs = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert tool_msgs[0]["content"] == "deps=None,round=1"

    async def test_defaulted_run_context_uses_default_when_deps_omitted(self) -> None:
        @tool
        def with_default(
            order_id: str, ctx: RunContext[_AppDeps] = _DEFAULT_CTX
        ) -> str:
            """Has a default RunContext."""
            return f"{ctx.deps.user_id}:{ctx.deps.db.get(order_id)}"

        provider1 = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="d1",
                            name="with_default",
                            arguments={"order_id": "ord-0"},
                        ),
                    ),
                ),
                LLMResponse(content="done"),
            ]
        )
        res1 = await react_loop(provider1, "Run", [with_default])
        tool_msgs1 = [m for m in res1.metadata["messages"] if m["role"] == "tool"]
        assert tool_msgs1[0]["content"] == "anon:default"

        provider2 = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="d2",
                            name="with_default",
                            arguments={"order_id": "ord-1"},
                        ),
                    ),
                ),
                LLMResponse(content="done"),
            ]
        )
        custom = _AppDeps(db=_FakeDB({"ord-1": "custom"}), user_id="eve")
        res2 = await react_loop(provider2, "Run", [with_default], deps=custom)
        tool_msgs2 = [m for m in res2.metadata["messages"] if m["role"] == "tool"]
        assert tool_msgs2[0]["content"] == "eve:custom"


# ---------------------------------------------------------------------------
# Security / ADR-015 guardrails
# ---------------------------------------------------------------------------


class TestGuardrailsAndSandboxIsolation:
    async def test_traces_approvals_and_checkpoints_never_contain_deps(self) -> None:
        @tool
        async def secret_lookup(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Lookup order using secret DB."""
            return ctx.deps.db.get(order_id)

        traces: list[TraceEvent] = []
        approval_payloads: list[dict[str, Any]] = []
        checkpoints: list[dict[str, Any]] = []

        def on_approval(req: ApprovalRequest) -> ApprovalDecision:
            approval_payloads.append(dict(req.metadata))
            return ApprovalDecision(approved=True)

        def on_checkpoint(_round: int, state: dict[str, Any]) -> None:
            # Must remain strictly JSON-serializable even with non-JSON deps.
            serialized = json.dumps(state)
            assert "internal-db-handle" not in serialized
            checkpoints.append(state)

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="sec-1",
                            name="secret_lookup",
                            arguments={"order_id": "ord-1"},
                        ),
                    ),
                ),
                LLMResponse(content="Done"),
            ]
        )
        deps = _AppDeps(
            db=_FakeDB({"ord-1": "ok"}, dsn="internal-db-handle"), user_id="frank"
        )

        await react_loop(
            provider,
            "Look up",
            [secret_lookup],
            deps=deps,
            trace=traces.append,
            redact_trace_args=False,
            approval_gate=ApprovalGate(on_approval),
            on_checkpoint=on_checkpoint,
        )

        start_events = [e for e in traces if e.kind == "tool_call_start"]
        assert len(start_events) == 1
        assert start_events[0].payload["arguments"] == {"order_id": "ord-1"}
        assert "ctx" not in start_events[0].payload["arguments"]

        assert len(approval_payloads) == 1
        assert approval_payloads[0]["arguments"] == {"order_id": "ord-1"}
        assert "ctx" not in approval_payloads[0]["arguments"]

        assert len(checkpoints) == 1

    async def test_model_cannot_spoof_context_param_in_arguments(self) -> None:
        @tool
        def lookup_order(ctx: RunContext[_AppDeps], order_id: str) -> str:
            """Look up an order."""
            return f"{ctx.deps.user_id}:{order_id}"

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="spoof-1",
                            name="lookup_order",
                            arguments={"order_id": "ord-1", "ctx": "evil"},
                        ),
                    ),
                ),
                LLMResponse(content="Handled error"),
            ]
        )
        deps = _AppDeps(db=_FakeDB({}), user_id="alice")
        result = await react_loop(provider, "Lookup", [lookup_order], deps=deps)
        tool_msgs = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert (
            "error" in tool_msgs[0]["content"].lower()
            or "invalid" in tool_msgs[0]["content"].lower()
        )

    async def test_concurrent_same_round_calls_timeout_and_truncation(self) -> None:
        seen_ids: list[tuple[str, str]] = []

        @tool
        async def fast_tool(ctx: RunContext[_AppDeps], label: str) -> str:
            """Fast tool returning a long string."""
            seen_ids.append((ctx.tool_call_id, ctx.tool_name))
            return f"{ctx.deps.user_id}:{label}:" + ("x" * 200)

        @tool(timeout=0.05)
        async def slow_tool(ctx: RunContext[_AppDeps]) -> str:
            """Slow tool that times out."""
            seen_ids.append((ctx.tool_call_id, ctx.tool_name))
            await asyncio.sleep(1.0)
            return ctx.deps.user_id

        provider = MockProvider(
            [
                LLMResponse(
                    content="",
                    tool_calls=(
                        ToolCall(
                            id="conc-1", name="fast_tool", arguments={"label": "a"}
                        ),
                        ToolCall(
                            id="conc-2", name="fast_tool", arguments={"label": "b"}
                        ),
                        ToolCall(id="conc-3", name="slow_tool", arguments={}),
                    ),
                ),
                LLMResponse(content="Finished"),
            ]
        )
        deps = _AppDeps(db=_FakeDB({}), user_id="grace")
        result = await react_loop(
            provider,
            "Run concurrently",
            [fast_tool, slow_tool],
            deps=deps,
            max_observation_chars=40,
        )

        assert result.value == "Finished"
        assert set(seen_ids) == {
            ("conc-1", "fast_tool"),
            ("conc-2", "fast_tool"),
            ("conc-3", "slow_tool"),
        }
        tool_msgs = [m for m in result.metadata["messages"] if m["role"] == "tool"]
        assert tool_msgs[0]["content"].startswith("grace:a:")
        assert tool_msgs[0]["content"].endswith("\n[truncated]")
        assert tool_msgs[1]["content"].startswith("grace:b:")
        assert tool_msgs[1]["content"].endswith("\n[truncated]")
        assert "timed out" in tool_msgs[2]["content"].lower()
