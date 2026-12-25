"""Shared pytest fixtures for ExecutionKit tests."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from executionkit._mock import MockProvider
from executionkit.engine import rate_bucket as rate_bucket_module
from executionkit.provider import LLMResponse, ToolCall


class FakeClock:
    """Deterministic monotonic clock; ``sleep`` advances virtual time."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        # A limiter that stopped refilling would wait forever; fail instead.
        assert len(self.sleeps) < 1000, "acquire() keeps sleeping"
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """Run the rate limiter on virtual time, so waits are exact and instant."""
    clock = FakeClock()
    monkeypatch.setattr(rate_bucket_module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(rate_bucket_module.asyncio, "sleep", clock.sleep)
    return clock


@pytest.fixture
def mock_provider() -> MockProvider:
    """Basic mock provider returning simple responses."""
    return MockProvider(responses=["Hello, world!"])


@pytest.fixture
def multi_response_provider() -> MockProvider:
    """Mock provider with multiple distinct responses for consensus testing."""
    return MockProvider(
        responses=["answer_a", "answer_a", "answer_a", "answer_b", "answer_a"]
    )


@pytest.fixture
def empty_provider() -> MockProvider:
    """Mock provider with no pre-configured responses (returns empty string)."""
    return MockProvider(responses=[])


@pytest.fixture
def make_llm_response():
    """Factory fixture to create LLMResponse objects with sensible defaults."""

    def _make(
        content: str = "",
        finish_reason: str = "stop",
        tool_calls: list[ToolCall] | None = None,
        input_tokens: int = 10,
        output_tokens: int = 5,
    ) -> LLMResponse:
        return LLMResponse(
            content=content,
            finish_reason=finish_reason,
            tool_calls=tuple(tool_calls or []),
            usage=MappingProxyType(
                {
                    "prompt_tokens": input_tokens,
                    "completion_tokens": output_tokens,
                }
            ),
        )

    return _make
