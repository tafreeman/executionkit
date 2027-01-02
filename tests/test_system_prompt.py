"""Tests for first-class ``system_prompt`` support across Kit and core patterns."""

from __future__ import annotations

from typing import Any

import pytest

from executionkit import (
    Kit,
    LLMResponse,
    MockProvider,
    PatternResult,
    Tool,
    ToolCall,
    consensus,
    map_reduce,
    pipe,
    react_loop,
    refine_loop,
    stream_react_loop,
    stream_structured,
    structured,
    structured_sync,
)
from executionkit.claude_sdk import _split_messages
from executionkit.cost import CostTracker
from executionkit.engine.messages import prompt_messages, system_message, user_message
from executionkit.patterns.react_loop import (
    _seed_messages,
    _summarize_trimmed_window,
    _trim_messages,
)
from executionkit.types import TextPart


def _make_search_tool() -> Tool:
    async def _search(query: str) -> str:
        return f"result for {query}"

    return Tool(
        name="search",
        description="Search",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
        execute=_search,
    )


def _tool_response(call_id: str = "tc1") -> LLMResponse:
    return LLMResponse(
        content="",
        tool_calls=(ToolCall(id=call_id, name="search", arguments={"query": "x"}),),
    )


class TestPromptMessagesHelper:
    """Unit tests for ``executionkit.engine.messages.prompt_messages``."""

    def test_with_system_prompt(self) -> None:
        msgs = prompt_messages("hello", "Rule")
        assert msgs == [
            {"role": "system", "content": "Rule"},
            {"role": "user", "content": "hello"},
        ]

    @pytest.mark.parametrize("system_prompt", [None, ""])
    def test_without_system_prompt(self, system_prompt: str | None) -> None:
        msgs = prompt_messages("hello", system_prompt)
        assert msgs == [{"role": "user", "content": "hello"}]

    def test_multimodal_prompt_with_system_prompt(self) -> None:
        msgs = prompt_messages([TextPart("describe")], "Rule")
        assert msgs == [
            {"role": "system", "content": "Rule"},
            {"role": "user", "content": [{"type": "text", "text": "describe"}]},
        ]


class TestConsensusSystemPrompt:
    async def test_consensus_with_system_prompt(self) -> None:
        provider = MockProvider(responses=["yes"])
        result = await consensus(
            provider, "Is 2+2=4?", num_samples=2, system_prompt="Rule"
        )
        assert result.value == "yes"
        assert len(provider.calls) == 2
        for call in provider.calls:
            assert call.messages == [
                {"role": "system", "content": "Rule"},
                {"role": "user", "content": "Is 2+2=4?"},
            ]

    async def test_consensus_without_system_prompt_unchanged(self) -> None:
        provider = MockProvider(responses=["yes"])
        await consensus(provider, "Is 2+2=4?", num_samples=1)
        assert provider.calls[0].messages == [{"role": "user", "content": "Is 2+2=4?"}]


class TestStructuredSystemPrompt:
    async def test_structured_initial_and_repair_preserve_system_prompt(self) -> None:
        provider = MockProvider(responses=["not json", '{"ok": true}'])
        result = await structured(
            provider,
            "Classify this",
            max_retries=2,
            system_prompt="Strict classifier",
        )
        assert result.value == {"ok": True}
        assert len(provider.calls) == 2
        # Initial call
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Strict classifier",
        }
        assert provider.calls[0].messages[1]["role"] == "user"
        # Repair call
        assert provider.calls[1].messages[0] == {
            "role": "system",
            "content": "Strict classifier",
        }
        assert provider.calls[1].messages[1]["role"] == "user"

    async def test_structured_multimodal_repair_preserves_system_prompt(self) -> None:
        provider = MockProvider(responses=["bad", '{"ok": true}'])
        result = await structured(
            provider,
            [TextPart("Classify image")],
            max_retries=2,
            system_prompt="Strict classifier",
        )
        assert result.value == {"ok": True}
        assert len(provider.calls) == 2
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Strict classifier",
        }
        assert provider.calls[1].messages[0] == {
            "role": "system",
            "content": "Strict classifier",
        }
        assert [m["role"] for m in provider.calls[1].messages] == [
            "system",
            "user",
            "assistant",
            "user",
        ]

    async def test_structured_none_produces_identical_messages(self) -> None:
        provider = MockProvider(responses=["bad", '{"ok": true}'])
        await structured(provider, "Classify this", max_retries=1, system_prompt=None)
        assert [m["role"] for m in provider.calls[0].messages] == ["user"]
        assert [m["role"] for m in provider.calls[1].messages] == ["user"]

    async def test_stream_structured_initial_and_repair_preserve_system_prompt(
        self,
    ) -> None:
        provider = MockProvider(responses=["not json", '{"ok": true}'])
        stream_result = await stream_structured(
            provider,
            "Classify this",
            max_retries=2,
            system_prompt="Strict stream rule",
        )
        snapshots = [ev async for ev in stream_result.structured_stream]
        assert snapshots[-1].is_final is True
        assert snapshots[-1].value == {"ok": True}
        assert len(provider.calls) == 2
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Strict stream rule",
        }
        assert provider.calls[1].messages[0] == {
            "role": "system",
            "content": "Strict stream rule",
        }

    async def test_structured_stream_true_forwards_system_prompt(self) -> None:
        provider = MockProvider(responses=['{"ok": true}'])
        stream_result = await structured(
            provider,
            "Classify",
            stream=True,
            system_prompt="Stream via structured",
        )
        snapshots = [ev async for ev in stream_result.structured_stream]
        assert snapshots[-1].value == {"ok": True}
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Stream via structured",
        }

    def test_structured_sync_forwards_system_prompt(self) -> None:
        provider = MockProvider(responses=['{"a": 1}'])
        result = structured_sync(provider, "Return JSON", system_prompt="Sync rule")
        assert result.value == {"a": 1}
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Sync rule",
        }


class TestRefineLoopSystemPrompt:
    async def test_refine_loop_preserves_system_prompt_and_isolates_evaluator(
        self,
    ) -> None:
        # Call 0: initial gen, Call 1: default eval (score 5 -> 0.5),
        # Call 2: refinement 1, Call 3: default eval (score 10 -> 1.0)
        provider = MockProvider(responses=["draft 1", "5", "draft 2", "10"])
        result = await refine_loop(
            provider,
            "Write a haiku",
            target_score=0.9,
            max_iterations=3,
            system_prompt="Always write in French.",
        )
        assert result.value == "draft 2"
        assert len(provider.calls) == 4

        # Initial generation has caller's system_prompt
        assert provider.calls[0].messages == [
            {"role": "system", "content": "Always write in French."},
            {"role": "user", "content": "Write a haiku"},
        ]
        # Default evaluator does NOT receive caller's system_prompt
        assert provider.calls[1].messages[0]["role"] == "system"
        assert "Always write in French." not in provider.calls[1].messages[0]["content"]
        assert "neutral quality scorer" in provider.calls[1].messages[0]["content"]

        # Refinement iteration preserves caller's system_prompt at index 0
        assert provider.calls[2].messages[0] == {
            "role": "system",
            "content": "Always write in French.",
        }
        assert [m["role"] for m in provider.calls[2].messages] == [
            "system",
            "user",
            "assistant",
            "user",
        ]
        # Second evaluator call is also isolated
        assert "Always write in French." not in provider.calls[3].messages[0]["content"]

    async def test_refine_loop_none_unchanged(self) -> None:
        provider = MockProvider(responses=["draft 1", "10"])
        await refine_loop(provider, "Write a haiku", target_score=0.9)
        assert provider.calls[0].messages == [
            {"role": "user", "content": "Write a haiku"}
        ]


class TestMapReduceSystemPrompt:
    async def test_shared_system_prompt_applies_to_both_phases(self) -> None:
        provider = MockProvider(responses=["m1", "m2", "final"])
        result = await map_reduce(
            provider,
            ["a", "b"],
            map_prompt_template="Map: {item}",
            reduce_prompt_template="Reduce: {mapped_outputs}",
            system_prompt="Shared rule",
        )
        assert result.value == "final"
        assert len(provider.calls) == 3
        for call in provider.calls:
            assert call.messages[0] == {"role": "system", "content": "Shared rule"}

    async def test_phase_overrides_and_empty_string_suppression(self) -> None:
        provider = MockProvider(responses=["m1", "final"])
        await map_reduce(
            provider,
            ["a"],
            map_prompt_template="Map: {item}",
            reduce_prompt_template="Reduce: {mapped_outputs}",
            system_prompt="Shared rule",
            map_system_prompt="Map-only rule",
            reduce_system_prompt="",
        )
        assert provider.calls[0].messages == [
            {"role": "system", "content": "Map-only rule"},
            {"role": "user", "content": "Map: a"},
        ]
        # Empty string suppresses shared system_prompt in reduce phase
        assert provider.calls[1].messages == [
            {"role": "user", "content": "Reduce: m1"},
        ]


class TestReactLoopSystemPromptAndTrimming:
    def test_seed_messages_deduplication_and_non_mutation(self) -> None:
        original = [{"role": "user", "content": "hi"}]
        seeded = _seed_messages(None, original, system_prompt="Rule")
        assert original == [{"role": "user", "content": "hi"}]
        assert seeded == [
            {"role": "system", "content": "Rule"},
            {"role": "user", "content": "hi"},
        ]

        # Same leading system message is not duplicated
        already = [
            {"role": "system", "content": "Rule"},
            {"role": "user", "content": "hi"},
        ]
        seeded_again = _seed_messages(None, already, system_prompt="Rule")
        assert seeded_again == already
        assert seeded_again is not already

        # Different leading system message prepends the new system prompt
        other = [
            {"role": "system", "content": "Old"},
            {"role": "user", "content": "hi"},
        ]
        seeded_diff = _seed_messages(None, other, system_prompt="New")
        assert seeded_diff[0] == {"role": "system", "content": "New"}
        assert seeded_diff[1] == {"role": "system", "content": "Old"}

    def test_trim_messages_pins_leading_system_and_first_user(self) -> None:
        msgs = [
            system_message("Rule"),
            user_message("task"),
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"},
        ]
        trimmed = _trim_messages(msgs, 4)
        assert trimmed == [msgs[0], msgs[1], msgs[4], msgs[5]]

        # When max_messages equals pinned prefix length (system + first user)
        trimmed_two = _trim_messages(msgs, 2)
        assert trimmed_two == [msgs[0], msgs[1]]

        # When max_messages == 1, leading system stays pinned
        trimmed_one = _trim_messages(msgs, 1)
        assert trimmed_one == [msgs[0]]

    def test_trim_messages_pins_multiple_leading_system_messages(self) -> None:
        msgs = [
            system_message("Rule 1"),
            system_message("Rule 2"),
            user_message("task"),
            {"role": "assistant", "content": "a1"},
            {"role": "assistant", "content": "a2"},
        ]
        trimmed = _trim_messages(msgs, 4)
        assert trimmed == [msgs[0], msgs[1], msgs[2], msgs[4]]

    async def test_summarize_trimmed_window_pins_system_and_first_user(self) -> None:
        history = [
            system_message("Rule"),
            user_message("task"),
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "u2"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "u3"},
        ]
        active = _trim_messages(history, 4)
        assert active == [history[0], history[1], history[4], history[5]]

        dropped_seen: list[list[dict[str, Any]]] = []

        async def _summ(dropped: Any) -> str:
            dropped_seen.append(list(dropped))
            return "condensed"

        window = await _summarize_trimmed_window(
            history, active, _summ, CostTracker(), {}
        )
        assert dropped_seen == [[history[2], history[3]]]
        assert window == [
            history[0],
            history[1],
            system_message("Summary of earlier conversation: condensed"),
            history[4],
            history[5],
        ]

    async def test_react_loop_with_system_prompt_trimming_and_summarizer(self) -> None:
        provider = MockProvider(
            responses=[
                _tool_response("tc1"),
                _tool_response("tc2"),
                _tool_response("tc3"),
                LLMResponse(content="final answer"),
            ]
        )

        async def _summ(dropped: Any) -> str:
            return f"{len(dropped)} dropped"

        result = await react_loop(
            provider,
            "find x",
            tools=[_make_search_tool()],
            max_rounds=8,
            max_history_messages=4,
            summarizer=_summ,
            system_prompt="Pinned system rule",
        )
        assert result.value == "final answer"
        assert result.metadata["messages_trimmed"] >= 1
        assert result.metadata["summarized"] >= 1
        for call in provider.calls:
            assert call.messages[0] == {
                "role": "system",
                "content": "Pinned system rule",
            }
            assert call.messages[1] == {"role": "user", "content": "find x"}

    async def test_stream_react_loop_with_system_prompt(self) -> None:
        provider = MockProvider(responses=[LLMResponse(content="streamed answer")])
        stream_result = await stream_react_loop(
            provider,
            "hello",
            system_prompt="Stream react rule",
        )
        text = "".join([chunk async for chunk in stream_result.text_stream])
        assert text == "streamed answer"
        assert provider.calls[0].messages == [
            {"role": "system", "content": "Stream react rule"},
            {"role": "user", "content": "hello"},
        ]


class TestKitSystemPrompt:
    async def test_kit_default_and_overrides_across_patterns(self) -> None:
        provider = MockProvider(
            responses=[
                "c1",  # consensus default
                "c2",  # consensus override
                "c3",  # consensus suppressed
                '{"x": 1}',  # structured default
                '{"x": 2}',  # stream_structured default
                '{"x": 3}',  # stream_structured suppressed
                "draft",  # refine gen
                "10",  # refine default eval
                "m1",  # map_reduce map
                "r1",  # map_reduce reduce
                "react ans",  # react default
                "stream_c",  # stream_consensus default
                "stream_c2",  # stream_consensus suppressed
                "stream_r",  # stream_react_loop default
            ]
        )
        kit = Kit(provider, system_prompt="Default rule")

        await kit.consensus("p1", num_samples=1)
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

        await kit.consensus("p2", num_samples=1, system_prompt="Override rule")
        assert provider.calls[1].messages[0] == {
            "role": "system",
            "content": "Override rule",
        }

        await kit.consensus("p3", num_samples=1, system_prompt="")
        assert provider.calls[2].messages == [{"role": "user", "content": "p3"}]

        await kit.structured("s1")
        assert provider.calls[3].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

        sr1 = await kit.stream_structured("s2")
        _ = [ev async for ev in sr1.structured_stream]
        assert provider.calls[4].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

        sr2 = await kit.stream_structured("s3", system_prompt="")
        _ = [ev async for ev in sr2.structured_stream]
        assert provider.calls[5].messages[0]["role"] == "user"

        await kit.refine("ref1", target_score=0.9)
        assert provider.calls[6].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }
        assert "Default rule" not in provider.calls[7].messages[0]["content"]

        await kit.map_reduce(
            ["i1"],
            map_prompt_template="Map {item}",
            reduce_prompt_template="Reduce {mapped_outputs}",
        )
        assert provider.calls[8].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }
        assert provider.calls[9].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

        await kit.react("q1", tools=[])
        assert provider.calls[10].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

        sc1 = await kit.stream_consensus("sc1")
        _ = [c async for c in sc1.text_stream]
        assert provider.calls[11].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

        sc2 = await kit.stream_consensus("sc2", system_prompt="")
        _ = [c async for c in sc2.text_stream]
        assert provider.calls[12].messages == [{"role": "user", "content": "sc2"}]

        srl = await kit.stream_react_loop("sr1")
        _ = [c async for c in srl.text_stream]
        assert provider.calls[13].messages[0] == {
            "role": "system",
            "content": "Default rule",
        }

    async def test_kit_turn_preserves_single_system_prompt_without_duplication(
        self,
    ) -> None:
        seed_msgs = [{"role": "user", "content": "prior"}]
        provider = MockProvider(responses=["reply 1", "reply 2"])
        kit = Kit(provider, system_prompt="Session rule", messages=seed_msgs)

        # Caller's seed_msgs must not be mutated
        await kit.turn("turn 1")
        await kit.turn("turn 2")
        assert seed_msgs == [{"role": "user", "content": "prior"}]

        system_msgs = [m for m in kit.messages if m.get("role") == "system"]
        assert system_msgs == [{"role": "system", "content": "Session rule"}]
        assert kit.messages[0] == {"role": "system", "content": "Session rule"}

        # Second provider call also has exactly one system message at index 0
        call2_systems = [
            m for m in provider.calls[1].messages if m.get("role") == "system"
        ]
        assert call2_systems == [{"role": "system", "content": "Session rule"}]


class TestPipeAndClaudeSdkCompatibility:
    async def test_pipe_forwards_system_prompt_via_filter_kwargs(self) -> None:
        provider = MockProvider(responses=["step1 out", '{"done": true}'])
        custom_step_called = False

        async def custom_step(prov: Any, prompt: str) -> PatternResult[str]:
            nonlocal custom_step_called
            custom_step_called = True
            return PatternResult(value=prompt)

        result = await pipe(
            provider,
            "start",
            consensus,
            custom_step,
            structured,
            num_samples=1,
            system_prompt="Pipeline rule",
        )
        assert custom_step_called is True
        assert result.value == {"done": True}
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Pipeline rule",
        }
        assert provider.calls[1].messages[0] == {
            "role": "system",
            "content": "Pipeline rule",
        }

    async def test_kit_pipe_inherits_default_system_prompt(self) -> None:
        provider = MockProvider(responses=["step1 out", '{"done": true}'])
        kit = Kit(provider, system_prompt="Kit pipe rule")
        result = await kit.pipe("start", consensus, structured, num_samples=1)
        assert result.value == {"done": True}
        assert provider.calls[0].messages[0] == {
            "role": "system",
            "content": "Kit pipe rule",
        }
        assert provider.calls[1].messages[0] == {
            "role": "system",
            "content": "Kit pipe rule",
        }

    def test_claude_sdk_split_messages_merges_system_cleanly(self) -> None:
        msgs = prompt_messages("hello", "Pattern rule")
        system, prompt = _split_messages(msgs)
        assert system == "Pattern rule"
        assert prompt == "hello"
