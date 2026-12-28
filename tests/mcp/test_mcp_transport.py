"""In-process coverage for the stdio transport loop (no subprocess).

Drives :meth:`MCPServer.serve` and :func:`serve_stdio` with ``io.StringIO``
streams so the newline-delimited framing, empty-line skipping, EOF handling,
the internal-error recovery branch, and the ``serve_stdio`` stdin/stdout wiring
are exercised directly by the fast suite (the subprocess test in
``test_mcp_stdio.py`` covers the real-process path separately).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import queue
import threading
import time
from typing import TYPE_CHECKING, Any

import pytest

from executionkit._mock import MockProvider
from executionkit.mcp import server as server_module
from executionkit.mcp._constants import (
    DEFAULT_MAX_CONCURRENT_REQUESTS,
    INTERNAL_ERROR,
    INVALID_REQUEST,
    META_CLIENT_CAPABILITIES,
    META_PROTOCOL_VERSION,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    STATELESS_PROTOCOL_VERSION,
)
from executionkit.mcp.server import MCPServer, serve_stdio

if TYPE_CHECKING:
    from collections.abc import Sequence

    from executionkit.provider import LLMResponse


def _lines(raw: str) -> list[dict]:
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


class TestServeLoop:
    async def test_serve_processes_requests_and_skips_notifications(self) -> None:
        provider = MockProvider(responses=["Paris"])
        server = MCPServer(provider_factory=lambda: provider)
        # A blank line (skipped), an initialize request, a notification (no
        # response), and a tools/list request — then EOF.
        reader = io.StringIO(
            "\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            + "\n"
        )
        writer = io.StringIO()

        await server.serve(reader, writer)

        responses = _lines(writer.getvalue())
        # Two responses: initialize (id 1) and tools/list (id 2); the
        # notification produces none.
        ids = [response["id"] for response in responses]
        assert ids == [1, 2]
        assert responses[0]["result"]["capabilities"] == {"tools": {}}
        assert {t["name"] for t in responses[1]["result"]["tools"]} == {
            "consensus",
            "react_loop",
        }

    async def test_serve_emits_parse_error_for_bad_line_and_continues(self) -> None:
        server = MCPServer(provider_factory=lambda: None)
        reader = io.StringIO(
            "{ this is not json\n"
            + json.dumps({"jsonrpc": "2.0", "id": 5, "method": "ping"})
            + "\n"
        )
        writer = io.StringIO()

        await server.serve(reader, writer)

        responses = _lines(writer.getvalue())
        # The bad line yields a parse error (loop does NOT terminate); the valid
        # ping still gets answered afterwards.
        assert responses[0]["error"]["code"] == PARSE_ERROR
        assert responses[1]["id"] == 5

    async def test_serve_stops_at_eof(self) -> None:
        server = MCPServer(provider_factory=lambda: None)
        writer = io.StringIO()
        # Empty input == immediate EOF; serve returns without writing anything.
        await server.serve(io.StringIO(""), writer)
        assert writer.getvalue() == ""


class TestProcessLineInternalError:
    async def test_dispatch_failure_becomes_internal_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = MCPServer(provider_factory=lambda: None)

        async def _boom(_message: object) -> dict:
            raise RuntimeError("dispatch exploded")

        # Force handle_message to raise so the transport's recovery branch runs.
        monkeypatch.setattr(server, "handle_message", _boom)
        response = await server._process_line(
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        )
        assert response is not None
        assert response["error"]["code"] == INTERNAL_ERROR
        # The id is recovered from the raw message even though dispatch failed.
        assert response["id"] == 3


class TestMainEntryPoint:
    def test_main_runs_serve_stdio(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from executionkit.mcp import __main__ as main_module

        called: list[bool] = []

        async def _fake_serve_stdio() -> None:
            called.append(True)

        monkeypatch.setattr(main_module, "serve_stdio", _fake_serve_stdio)
        main_module.main()
        assert called == [True]

    def test_main_suppresses_keyboard_interrupt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from executionkit.mcp import __main__ as main_module

        async def _interrupt() -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(main_module, "serve_stdio", _interrupt)
        # main() must swallow KeyboardInterrupt (normal stdio-server shutdown).
        main_module.main()


class TestServeStdio:
    async def test_serve_stdio_uses_stdin_stdout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = MockProvider(responses=["ok"])
        fake_stdin = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 0,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            + "\n"
        )
        fake_stdout = io.StringIO()
        # io.StringIO has no reconfigure(), so serve_stdio's getattr guard skips
        # the UTF-8 reconfigure step cleanly on these fakes.
        monkeypatch.setattr(server_module.sys, "stdin", fake_stdin)
        monkeypatch.setattr(server_module.sys, "stdout", fake_stdout)

        await serve_stdio(provider_factory=lambda: provider)

        responses = _lines(fake_stdout.getvalue())
        assert responses[0]["id"] == 0
        assert responses[1]["id"] == 1
        assert {t["name"] for t in responses[1]["result"]["tools"]} == {
            "consensus",
            "react_loop",
        }


class _QueueReader:
    """Blocking text reader backed by a thread-safe queue for streaming tests."""

    def __init__(self) -> None:
        self._queue: queue.Queue[str] = queue.Queue()

    def push(self, payload: dict[str, Any]) -> None:
        self._queue.put(json.dumps(payload) + "\n")

    def close(self) -> None:
        self._queue.put("")

    def readline(self) -> str:
        return self._queue.get()


class _NotifyingWriter:
    """Text writer that notifies an asyncio.Queue whenever a JSON line is flushed."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._buffer = io.StringIO()
        self.lines: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def write(self, data: str) -> int:
        return self._buffer.write(data)

    def flush(self) -> None:
        raw = self._buffer.getvalue()
        if not raw:
            return
        self._buffer = io.StringIO()
        for line in raw.splitlines():
            if line.strip():
                self._loop.call_soon_threadsafe(self.lines.put_nowait, json.loads(line))


class _ChunkedRaceWriter:
    """Writer that sleeps mid-line and detects concurrent write() overlap."""

    def __init__(self) -> None:
        self._chunks: list[str] = []
        self._state_lock = threading.Lock()
        self._active_writers = 0
        self.overlapping_writes = 0

    def write(self, data: str) -> int:
        with self._state_lock:
            self._active_writers += 1
            if self._active_writers > 1:
                self.overlapping_writes += 1
        try:
            midpoint = max(1, len(data) // 2)
            self._chunks.append(data[:midpoint])
            time.sleep(0.001)
            self._chunks.append(data[midpoint:])
            return len(data)
        finally:
            with self._state_lock:
                self._active_writers -= 1

    def flush(self) -> None:
        return None

    def getvalue(self) -> str:
        return "".join(self._chunks)


class _GatedProvider(MockProvider):
    """MockProvider whose complete() blocks on an asyncio.Event."""

    def __init__(
        self,
        *,
        started: asyncio.Event,
        release: asyncio.Event,
        response: str = "done",
    ) -> None:
        super().__init__(responses=[response])
        self._started = started
        self._release = release
        self.cancelled = False

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self._started.set()
        try:
            await self._release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return await super().complete(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            **kwargs,
        )


class _DelayedProvider(MockProvider):
    """MockProvider whose complete() sleeps and tracks peak concurrency."""

    def __init__(self, *, delay: float, response: str = "ok") -> None:
        super().__init__(responses=[response])
        self._delay = delay
        self.active = 0
        self.max_active = 0

    async def complete(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        tools: Sequence[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self._delay)
            return await super().complete(
                messages,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                **kwargs,
            )
        finally:
            self.active -= 1


def _init_request(request_id: int = 1) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
    }


def _consensus_request(request_id: int, prompt: str = "hello") -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": "consensus", "arguments": {"prompt": prompt, "n": 1}},
    }


def _stateless_request(
    request_id: int,
    method: str,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    meta = {
        META_PROTOCOL_VERSION: STATELESS_PROTOCOL_VERSION,
        META_CLIENT_CAPABILITIES: {},
    }
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": {**(params or {}), "_meta": meta},
    }


def _stateless_consensus_request(
    request_id: int, prompt: str = "hello"
) -> dict[str, Any]:
    return _stateless_request(
        request_id,
        "tools/call",
        {"name": "consensus", "arguments": {"prompt": prompt, "n": 1}},
    )


class TestConcurrentDispatch:
    async def test_fast_requests_complete_before_slow_tool_call(self) -> None:
        loop = asyncio.get_running_loop()
        tool_started = asyncio.Event()
        release_tool = asyncio.Event()
        provider = _GatedProvider(
            started=tool_started, release=release_tool, response="final answer"
        )
        server = MCPServer(provider_factory=lambda: provider)
        reader = _QueueReader()
        writer = _NotifyingWriter(loop)

        serve_task = asyncio.create_task(server.serve(reader, writer))  # type: ignore[arg-type]
        try:
            reader.push(_init_request(1))
            init_resp = await asyncio.wait_for(writer.lines.get(), timeout=2.0)
            assert init_resp["id"] == 1

            reader.push(_consensus_request(2, prompt="slow question"))
            await asyncio.wait_for(tool_started.wait(), timeout=2.0)

            started_fast = time.monotonic()
            reader.push({"jsonrpc": "2.0", "id": 3, "method": "ping"})
            reader.push({"jsonrpc": "2.0", "id": 4, "method": "tools/list"})

            fast_responses = [
                await asyncio.wait_for(writer.lines.get(), timeout=1.0),
                await asyncio.wait_for(writer.lines.get(), timeout=1.0),
            ]
            fast_elapsed = time.monotonic() - started_fast

            # Both fast control requests arrived while the slow tool is still blocked.
            assert not release_tool.is_set()
            assert {resp["id"] for resp in fast_responses} == {3, 4}
            assert fast_elapsed < 0.5

            release_tool.set()
            tool_resp = await asyncio.wait_for(writer.lines.get(), timeout=2.0)
            assert tool_resp["id"] == 2
            assert tool_resp["result"]["isError"] is False
            assert "final answer" in tool_resp["result"]["content"][0]["text"]
        finally:
            release_tool.set()
            reader.close()
            await asyncio.wait_for(serve_task, timeout=2.0)

    async def test_parallel_tool_calls_overlap_wall_time(self) -> None:
        delay = 0.15
        count = 4
        provider = _DelayedProvider(delay=delay, response="parallel")
        server = MCPServer(
            provider_factory=lambda: provider,
            max_concurrent_requests=count,
        )
        lines = [
            json.dumps(_init_request(1)),
            *(json.dumps(_consensus_request(i + 2, f"q{i}")) for i in range(count)),
        ]
        reader = io.StringIO("\n".join(lines) + "\n")
        writer = io.StringIO()

        start = time.monotonic()
        await server.serve(reader, writer)
        elapsed = time.monotonic() - start

        responses = _lines(writer.getvalue())
        assert len(responses) == count + 1
        assert responses[0]["id"] == 1
        assert {resp["id"] for resp in responses[1:]} == {2, 3, 4, 5}
        assert provider.max_active >= 2
        # Sequential execution would take at least count * delay (0.60s).
        assert elapsed < count * delay * 0.75

    async def test_semaphore_bounds_in_flight_concurrency(self) -> None:
        provider = _DelayedProvider(delay=0.05, response="bounded")
        server = MCPServer(
            provider_factory=lambda: provider,
            max_concurrent_requests=2,
        )
        lines = [
            json.dumps(_init_request(1)),
            *(json.dumps(_consensus_request(i + 2, f"q{i}")) for i in range(6)),
        ]
        reader = io.StringIO("\n".join(lines) + "\n")
        writer = io.StringIO()

        await server.serve(reader, writer)

        responses = _lines(writer.getvalue())
        assert len(responses) == 7
        assert {resp["id"] for resp in responses} == {1, 2, 3, 4, 5, 6, 7}
        assert provider.max_active == 2

    async def test_concurrent_responses_do_not_interleave_stdout_lines(self) -> None:
        provider = MockProvider(responses=["payload-" + ("x" * 200)])
        server = MCPServer(provider_factory=lambda: provider)
        requests: list[dict[str, Any]] = [_init_request(0)]
        for i in range(1, 21):
            if i % 3 == 0:
                requests.append({"jsonrpc": "2.0", "id": i, "method": "ping"})
            elif i % 3 == 1:
                requests.append({"jsonrpc": "2.0", "id": i, "method": "tools/list"})
            else:
                requests.append(_consensus_request(i, f"prompt-{i}"))

        reader = io.StringIO("".join(json.dumps(req) + "\n" for req in requests))
        writer = _ChunkedRaceWriter()

        await server.serve(reader, writer)  # type: ignore[arg-type]

        assert writer.overlapping_writes == 0
        raw_lines = [line for line in writer.getvalue().splitlines() if line.strip()]
        parsed = [json.loads(line) for line in raw_lines]
        assert len(parsed) == 21
        assert {resp["id"] for resp in parsed} == set(range(21))

    async def test_serve_cancellation_cancels_active_tool_tasks_cleanly(self) -> None:
        loop = asyncio.get_running_loop()
        tool_started = asyncio.Event()
        never_release = asyncio.Event()
        provider = _GatedProvider(started=tool_started, release=never_release)
        server = MCPServer(provider_factory=lambda: provider)
        reader = _QueueReader()
        writer = _NotifyingWriter(loop)

        serve_task = asyncio.create_task(server.serve(reader, writer))  # type: ignore[arg-type]
        try:
            reader.push(_init_request(1))
            init_resp = await asyncio.wait_for(writer.lines.get(), timeout=2.0)
            assert init_resp["id"] == 1

            reader.push(_consensus_request(2, prompt="hang"))
            await asyncio.wait_for(tool_started.wait(), timeout=2.0)

            serve_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await serve_task

            assert provider.cancelled is True
        finally:
            reader.close()

    async def test_unhandled_writer_error_is_logged_without_leaking_task(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        server = MCPServer(provider_factory=lambda: None)
        calls = 0
        original_write = server._write_message

        def _flaky_write(writer: Any, message: dict[str, Any]) -> None:
            nonlocal calls
            calls += 1
            if message.get("id") == 2:
                raise OSError("broken pipe")
            original_write(writer, message)

        monkeypatch.setattr(server, "_write_message", _flaky_write)

        reader = io.StringIO(
            json.dumps(_init_request(1))
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"})
            + "\n"
        )
        writer = io.StringIO()

        with caplog.at_level(logging.ERROR, logger="executionkit.mcp.server"):
            await server.serve(reader, writer)

        responses = _lines(writer.getvalue())
        assert {resp["id"] for resp in responses} == {1, 3}
        assert calls == 3
        assert any(
            "Unhandled exception in MCP request task" in rec.message
            for rec in caplog.records
        )

    @pytest.mark.parametrize("bad_limit", [0, -1, True, False])
    def test_invalid_max_concurrent_requests_raises(self, bad_limit: Any) -> None:
        with pytest.raises(ValueError, match="max_concurrent_requests"):
            MCPServer(provider_factory=lambda: None, max_concurrent_requests=bad_limit)

    def test_default_max_concurrent_requests_is_positive(self) -> None:
        server = MCPServer(provider_factory=lambda: None)
        assert DEFAULT_MAX_CONCURRENT_REQUESTS >= 1
        assert server._max_concurrent_requests == DEFAULT_MAX_CONCURRENT_REQUESTS

    async def test_stateless_fast_requests_complete_before_slow_tool_call(self) -> None:
        loop = asyncio.get_running_loop()
        tool_started = asyncio.Event()
        release_tool = asyncio.Event()
        provider = _GatedProvider(
            started=tool_started, release=release_tool, response="stateless answer"
        )
        server = MCPServer(provider_factory=lambda: provider)
        reader = _QueueReader()
        writer = _NotifyingWriter(loop)

        serve_task = asyncio.create_task(server.serve(reader, writer))  # type: ignore[arg-type]
        try:
            reader.push(_stateless_consensus_request(1, prompt="slow question"))
            await asyncio.wait_for(tool_started.wait(), timeout=2.0)

            started_fast = time.monotonic()
            reader.push(_stateless_request(2, "tools/list"))
            reader.push(_stateless_request(3, "server/discover"))

            fast_responses = [
                await asyncio.wait_for(writer.lines.get(), timeout=1.0),
                await asyncio.wait_for(writer.lines.get(), timeout=1.0),
            ]
            fast_elapsed = time.monotonic() - started_fast

            # Both fast stateless requests arrived while the slow tool is still blocked.
            assert not release_tool.is_set()
            assert {resp["id"] for resp in fast_responses} == {2, 3}
            assert fast_elapsed < 0.5
            assert server._initialized is False

            release_tool.set()
            tool_resp = await asyncio.wait_for(writer.lines.get(), timeout=2.0)
            assert tool_resp["id"] == 1
            assert tool_resp["result"]["isError"] is False
            assert "stateless answer" in tool_resp["result"]["content"][0]["text"]
            assert tool_resp["result"]["resultType"] == "complete"
            assert server._initialized is False
        finally:
            release_tool.set()
            reader.close()
            await asyncio.wait_for(serve_task, timeout=2.0)

    async def test_stateless_parallel_tool_calls_respect_semaphore(self) -> None:
        delay = 0.08
        limit = 2
        count = 6
        provider = _DelayedProvider(delay=delay, response="bounded-stateless")
        server = MCPServer(
            provider_factory=lambda: provider,
            max_concurrent_requests=limit,
        )
        lines = [
            json.dumps(_stateless_consensus_request(i + 1, f"q{i}"))
            for i in range(count)
        ]
        reader = io.StringIO("\n".join(lines) + "\n")
        writer = io.StringIO()

        start = time.monotonic()
        await server.serve(reader, writer)
        elapsed = time.monotonic() - start

        responses = _lines(writer.getvalue())
        assert len(responses) == count
        assert {resp["id"] for resp in responses} == set(range(1, count + 1))
        assert provider.max_active == limit
        # Sequential execution would take at least count * delay (0.48s).
        assert elapsed < count * delay * 0.85
        assert server._initialized is False

    async def test_mixed_stateless_and_initialize_preserves_session_isolation(
        self,
    ) -> None:
        loop = asyncio.get_running_loop()
        tool_started = asyncio.Event()
        release_tool = asyncio.Event()
        provider = _GatedProvider(
            started=tool_started, release=release_tool, response="mixed answer"
        )
        server = MCPServer(provider_factory=lambda: provider)
        reader = _QueueReader()
        writer = _NotifyingWriter(loop)

        serve_task = asyncio.create_task(server.serve(reader, writer))  # type: ignore[arg-type]
        try:
            # Start a slow stateless tool call; session remains uninitialized.
            reader.push(_stateless_consensus_request(1, prompt="in-flight"))
            await asyncio.wait_for(tool_started.wait(), timeout=2.0)

            # A stateless "initialize" is rejected and does not open a session.
            reader.push(_stateless_request(2, "initialize"))
            stateless_init = await asyncio.wait_for(writer.lines.get(), timeout=1.0)
            assert stateless_init["id"] == 2
            assert stateless_init["error"]["code"] == METHOD_NOT_FOUND
            assert server._initialized is False

            # A legacy request before handshake is still rejected inline.
            reader.push({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            uninit_resp = await asyncio.wait_for(writer.lines.get(), timeout=1.0)
            assert uninit_resp["id"] == 3
            assert uninit_resp["error"]["code"] == INVALID_REQUEST
            assert "initialize" in uninit_resp["error"]["message"]
            assert server._initialized is False

            # A legacy initialize runs inline while the stateless call is blocked.
            reader.push(_init_request(4))
            init_resp = await asyncio.wait_for(writer.lines.get(), timeout=1.0)
            assert init_resp["id"] == 4
            assert init_resp["result"]["capabilities"] == {"tools": {}}
            assert server._initialized is True

            # Subsequent legacy tools/list succeeds with legacy response shape.
            reader.push({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})
            legacy_list = await asyncio.wait_for(writer.lines.get(), timeout=1.0)
            assert legacy_list["id"] == 5
            assert "tools" in legacy_list["result"]
            assert "resultType" not in legacy_list["result"]

            # Release the in-flight stateless call and verify it completes cleanly.
            assert not release_tool.is_set()
            release_tool.set()
            tool_resp = await asyncio.wait_for(writer.lines.get(), timeout=2.0)
            assert tool_resp["id"] == 1
            assert tool_resp["result"]["isError"] is False
            assert "mixed answer" in tool_resp["result"]["content"][0]["text"]
            assert tool_resp["result"]["resultType"] == "complete"
        finally:
            release_tool.set()
            reader.close()
            await asyncio.wait_for(serve_task, timeout=2.0)

    async def test_non_dict_json_before_initialize_runs_inline_in_order(self) -> None:
        server = MCPServer(provider_factory=lambda: None)
        reader = io.StringIO("[1, 2]\n" + json.dumps(_init_request(1)) + "\n")
        writer = io.StringIO()

        await server.serve(reader, writer)

        responses = _lines(writer.getvalue())
        assert len(responses) == 2
        assert responses[0]["error"]["code"] == INVALID_REQUEST
        assert responses[1]["id"] == 1
        assert responses[1]["result"]["capabilities"] == {"tools": {}}
