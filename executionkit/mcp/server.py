"""JSON-RPC 2.0 dispatch and stdio transport for the ExecutionKit MCP server.

The protocol surface is deliberately small and correct:

* **Transport** — stdio only: newline-delimited JSON-RPC 2.0 messages read from
  stdin and written to stdout, UTF-8. One JSON object per line.
* **Handshake** — up to revision ``2025-11-25``, ``initialize`` (negotiate
  ``protocolVersion``; advertise only the ``tools`` capability) followed by the
  ``notifications/initialized`` notification.
* **No handshake** — a request whose ``_meta`` names a protocol version is
  served on its own, as revision ``2026-07-28`` requires. ``server/discover``
  says what the server supports. See ADR-017.
* **Tools** — ``tools/list`` returns JSON-Schema tool definitions; ``tools/call``
  executes a tool and returns an MCP ``content`` result. Tool-level failures are
  returned as ``isError: True`` results (not JSON-RPC errors); malformed frames
  and unknown methods return the standard JSON-RPC error codes.
* **ping** — answered with an empty result.

Notifications (requests without an ``id``) never receive a response; unknown
notifications are ignored silently per JSON-RPC.

The dispatch layer (:meth:`MCPServer.handle_message`) is pure and in-process
testable: feed it a decoded request dict and it returns the response dict (or
``None`` for notifications) — no subprocess or real I/O required. A
``provider_factory`` is injectable so tests can supply a ``MockProvider``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import TYPE_CHECKING, Any

import executionkit
from executionkit.mcp._constants import (
    DEFAULT_MAX_CONCURRENT_REQUESTS,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    JSONRPC_VERSION,
    LIST_TTL_MS,
    META_CLIENT_CAPABILITIES,
    META_PROTOCOL_VERSION,
    META_SERVER_INFO,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSION,
    SERVER_NAME,
    STATELESS_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    UNSUPPORTED_PROTOCOL_VERSION,
)
from executionkit.mcp.tools import (
    ProviderFactory,
    ToolExecutionError,
    _memoize_provider,
    get_handler,
    list_tools,
    provider_from_env,
)

if TYPE_CHECKING:
    from typing import TextIO

logger = logging.getLogger(__name__)

# Sentinel distinguishing "no id present" (a notification) from a real id whose
# value happens to be ``None``. JSON-RPC forbids that, but we treat a literal
# null id as a request needing a response, and an absent id as a notification.
_NO_ID: Any = object()


def _classify_line(raw: str) -> tuple[bool, bool]:
    """Classify a raw JSON-RPC line as ``(is_initialize, is_stateless)``.

    Parses *raw* once so :meth:`MCPServer.serve` can decide whether to run the
    line inline or dispatch it through the concurrency pool. A line is
    stateless when ``params`` is a dict containing a ``_meta`` dict with
    :data:`META_PROTOCOL_VERSION`, matching :meth:`MCPServer.handle_message`.
    """
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        return (False, False)
    if not isinstance(message, dict):
        return (False, False)
    params = message.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    is_stateless = isinstance(meta, dict) and META_PROTOCOL_VERSION in meta
    is_initialize = not is_stateless and message.get("method") == "initialize"
    return (is_initialize, is_stateless)


def _error_response(request_id: Any, code: int, message: str) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response object."""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result_response(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response object."""
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def _server_info() -> dict[str, Any]:
    """Return the name and version that the server reports about itself."""
    return {"name": SERVER_NAME, "version": executionkit.__version__}


def _negotiate_protocol_version(requested: Any) -> str:
    """Return the protocol version to report back to the client.

    Echo the client's requested version when we support it; otherwise respond
    with our own preferred (newest supported) version, per the MCP
    version-negotiation rule. A client that cannot speak the version it gets
    back is expected to disconnect — the spec puts that decision on the client,
    so refusing the handshake here would only remove its chance to make it.

    A client proposing a handshake-free revision (``2026-07-28`` or later) lands
    in the fallback branch and is answered with the newest handshake revision,
    because its request arrived as an ``initialize`` frame, which those
    revisions do not define.
    """
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return PROTOCOL_VERSION


class MCPServer:
    """MCP protocol dispatcher for ExecutionKit tools.

    Holds the (injectable) provider factory and the post-``initialize`` state.
    :meth:`handle_message` maps one decoded JSON-RPC message to its response
    (or ``None`` for notifications); :meth:`serve` drives the stdio loop.
    """

    def __init__(
        self,
        provider_factory: ProviderFactory | None = None,
        *,
        max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS,
    ) -> None:
        """Create a server.

        Args:
            provider_factory: Zero-arg callable returning an
                :class:`~executionkit.provider.LLMProvider` or ``None`` when
                unconfigured. Defaults to
                :func:`~executionkit.mcp.tools.provider_from_env`. Inject a
                factory returning a ``MockProvider`` in tests.
            max_concurrent_requests: Maximum number of post-handshake or
                stateless request tasks allowed to run concurrently in
                :meth:`serve`. Must be a positive integer. Defaults to
                :data:`~executionkit.mcp._constants.DEFAULT_MAX_CONCURRENT_REQUESTS`.
        """
        if (
            not isinstance(max_concurrent_requests, int)
            or isinstance(max_concurrent_requests, bool)
            or max_concurrent_requests < 1
        ):
            raise ValueError("max_concurrent_requests must be a positive integer")
        # Memoize only the default env factory: each Provider it builds may own
        # an httpx.AsyncClient (with the executionkit[httpx] extra installed),
        # so constructing one per tools/call would leak clients. An injected
        # factory stays caller-managed and is invoked as-is.
        self._provider_factory: ProviderFactory = (
            provider_factory
            if provider_factory is not None
            else _memoize_provider(provider_from_env)
        )
        self._max_concurrent_requests: int = max_concurrent_requests
        self._initialized: bool = False

    # -- request handlers ---------------------------------------------------

    def _handle_initialize(
        self, request_id: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Handle the ``initialize`` handshake request."""
        self._initialized = True
        protocol_version = _negotiate_protocol_version(params.get("protocolVersion"))
        result = {
            "protocolVersion": protocol_version,
            # Advertise ONLY the tools capability — resources/prompts/sampling
            # are intentionally not implemented.
            "capabilities": {"tools": {}},
            "serverInfo": _server_info(),
        }
        return _result_response(request_id, result)

    def _handle_tools_list(self, request_id: Any) -> dict[str, Any]:
        """Handle ``tools/list`` — return the JSON-Schema tool definitions."""
        return _result_response(request_id, {"tools": list_tools()})

    async def _handle_tools_call(
        self, request_id: Any, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Handle ``tools/call`` — dispatch to a tool handler.

        A successful call returns an MCP result with ``content`` and
        ``isError: False``. A tool-level failure (unknown tool, bad arguments,
        missing provider, or an unexpected exception in the handler) returns
        ``isError: True`` with a message — never a JSON-RPC error — so the model
        receives an error result it can act on. Only a structurally invalid
        ``params`` object yields a JSON-RPC ``INVALID_PARAMS`` error.
        """
        name = params.get("name")
        if not isinstance(name, str):
            return _error_response(
                request_id, INVALID_PARAMS, "tools/call requires a string 'name'"
            )
        raw_arguments = params.get("arguments", {})
        if not isinstance(raw_arguments, dict):
            return _error_response(
                request_id, INVALID_PARAMS, "tools/call 'arguments' must be an object"
            )

        handler = get_handler(name)
        if handler is None:
            return _result_response(
                request_id, _tool_error_content(f"Unknown tool: '{name}'")
            )

        try:
            text = await handler(raw_arguments, self._provider_factory)
        except ToolExecutionError as exc:
            return _result_response(request_id, _tool_error_content(str(exc)))
        except Exception as exc:
            # Defensive: any unexpected handler error becomes an isError result
            # (type name only — the message may carry provider/argument detail)
            # rather than crashing the server or leaking internals to the client.
            return _result_response(
                request_id,
                _tool_error_content(f"Tool '{name}' failed: {type(exc).__name__}"),
            )
        return _result_response(request_id, _tool_success_content(text))

    async def _handle_stateless(
        self,
        request_id: Any,
        method: str,
        params: dict[str, Any],
        meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Serve one request that names its own protocol version in *meta*.

        Nothing is remembered between requests, so a client with a handshake
        and one without can use the same process.
        """
        requested = meta[META_PROTOCOL_VERSION]
        supported = sorted(
            {STATELESS_PROTOCOL_VERSION, *SUPPORTED_PROTOCOL_VERSIONS}, reverse=True
        )
        if requested != STATELESS_PROTOCOL_VERSION:
            response = _error_response(
                request_id, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version"
            )
            response["error"]["data"] = {
                "supported": supported,
                "requested": requested,
            }
            return response
        if not isinstance(meta.get(META_CLIENT_CAPABILITIES), dict):
            return _error_response(
                request_id,
                INVALID_PARAMS,
                f"Request '_meta' requires an object '{META_CLIENT_CAPABILITIES}'",
            )

        if method == "server/discover":
            response = _result_response(
                request_id,
                {"supportedVersions": supported, "capabilities": {"tools": {}}},
            )
        elif method == "tools/list":
            response = self._handle_tools_list(request_id)
        elif method == "tools/call":
            response = await self._handle_tools_call(request_id, params)
        else:
            return _error_response(
                request_id, METHOD_NOT_FOUND, f"Method not found: '{method}'"
            )

        if "result" in response:
            result = response["result"]
            result["resultType"] = "complete"
            result["_meta"] = {META_SERVER_INFO: _server_info()}
            if method != "tools/call":
                result["ttlMs"] = LIST_TTL_MS
                result["cacheScope"] = "public"
        return response

    # -- dispatch -----------------------------------------------------------

    async def handle_message(self, message: Any) -> dict[str, Any] | None:
        """Dispatch one decoded JSON-RPC message and return the response.

        Returns ``None`` when *message* is a notification (no ``id``), so the
        transport writes nothing back. Returns a response dict for requests,
        including JSON-RPC error responses for malformed requests and unknown
        methods.
        """
        if not isinstance(message, dict):
            return _error_response(
                None, INVALID_REQUEST, "JSON-RPC message must be an object"
            )

        request_id = message.get("id", _NO_ID)
        is_notification = request_id is _NO_ID

        if message.get("jsonrpc") != JSONRPC_VERSION:
            if is_notification:
                return None
            return _error_response(
                request_id,
                INVALID_REQUEST,
                f"Request 'jsonrpc' must be '{JSONRPC_VERSION}'",
            )

        method = message.get("method")

        if not isinstance(method, str):
            if is_notification:
                return None
            return _error_response(
                request_id, INVALID_REQUEST, "Request 'method' must be a string"
            )

        params = message.get("params", {})
        if not isinstance(params, dict):
            params = {}

        # Notifications: never respond. Unknown notifications are ignored.
        if is_notification:
            return None

        meta = params.get("_meta")
        if isinstance(meta, dict) and META_PROTOCOL_VERSION in meta:
            return await self._handle_stateless(request_id, method, params, meta)

        # MCP handshake gating: before a successful `initialize`, only
        # `initialize` itself and `ping` are served.
        if not self._initialized and method not in ("initialize", "ping"):
            return _error_response(
                request_id,
                INVALID_REQUEST,
                "Server not initialized: send 'initialize' before other requests",
            )

        if method == "initialize":
            return self._handle_initialize(request_id, params)
        if method == "ping":
            return _result_response(request_id, {})
        if method == "tools/list":
            return self._handle_tools_list(request_id)
        if method == "tools/call":
            return await self._handle_tools_call(request_id, params)

        return _error_response(
            request_id, METHOD_NOT_FOUND, f"Method not found: '{method}'"
        )

    # -- stdio transport ----------------------------------------------------

    async def serve(self, reader: TextIO, writer: TextIO) -> None:
        """Run the newline-delimited JSON-RPC loop over *reader*/*writer*.

        Reads one JSON object per line from *reader* until EOF. Legacy
        pre-handshake and ``initialize`` lines execute inline so
        ``self._initialized`` updates before the next pipelined line is read;
        post-handshake lines and stateless ``2026-07-28`` lines (carrying
        :data:`META_PROTOCOL_VERSION` in ``params._meta``) are dispatched as
        bounded :class:`asyncio.Task` instances (capped by
        ``max_concurrent_requests``) so fast requests (``ping``, ``tools/list``,
        ``server/discover``) and concurrent ``tools/call`` invocations do not
        stall behind a slow tool call. All writes to *writer* are serialized by
        a single :class:`asyncio.Lock` so concurrent tasks never interleave
        partial JSON lines. On EOF, all in-flight tasks are drained before
        returning; if :meth:`serve` is cancelled, all in-flight tasks are
        cancelled and awaited before re-raising.

        *reader* and *writer* are blocking text streams (e.g. ``sys.stdin`` /
        ``sys.stdout``); the blocking ``readline``/``write`` calls are moved off
        the event loop with :func:`asyncio.to_thread`, so concurrent tool work
        inside :meth:`handle_message` (e.g. ``consensus`` fan-out) still runs.
        This thread-based approach is portable to Windows, where wrapping the
        standard stdio handles in asyncio pipe transports is not supported.
        """
        semaphore = asyncio.Semaphore(self._max_concurrent_requests)
        write_lock = asyncio.Lock()
        in_flight: set[asyncio.Task[None]] = set()

        async def _handle_and_write(raw: str) -> None:
            response = await self._process_line(raw)
            if response is not None:
                async with write_lock:
                    await asyncio.to_thread(self._write_message, writer, response)

        def _on_task_done(done_task: asyncio.Task[None]) -> None:
            in_flight.discard(done_task)
            semaphore.release()
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.error("Unhandled exception in MCP request task", exc_info=exc)

        try:
            while True:
                line = await asyncio.to_thread(reader.readline)
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                is_initialize, is_stateless = _classify_line(stripped)
                if is_initialize or (not self._initialized and not is_stateless):
                    await _handle_and_write(stripped)
                    continue
                await semaphore.acquire()
                try:
                    task = asyncio.create_task(_handle_and_write(stripped))
                except BaseException:
                    semaphore.release()
                    raise
                in_flight.add(task)
                task.add_done_callback(_on_task_done)
            if in_flight:
                await asyncio.gather(*list(in_flight), return_exceptions=True)
        except BaseException:
            pending = list(in_flight)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            raise

    async def _process_line(self, raw: str) -> dict[str, Any] | None:
        """Decode one raw line into a response dict (or ``None`` for notifications)."""
        try:
            message = json.loads(raw)
        except json.JSONDecodeError:
            return _error_response(None, PARSE_ERROR, "Parse error: invalid JSON")
        try:
            return await self.handle_message(message)
        except Exception:
            # A bug in dispatch must not kill the transport loop; report an
            # internal error keyed to the request id when we can recover it.
            request_id = message.get("id") if isinstance(message, dict) else None
            return _error_response(request_id, INTERNAL_ERROR, "Internal server error")

    @staticmethod
    def _write_message(writer: TextIO, message: dict[str, Any]) -> None:
        """Serialise *message* to a single JSON line and flush it.

        Runs on a worker thread (via :func:`asyncio.to_thread`); the flush
        guarantees the client sees the response before the next blocking read.
        """
        writer.write(json.dumps(message) + "\n")
        writer.flush()


async def handle_message(
    message: Any, provider_factory: ProviderFactory | None = None
) -> dict[str, Any] | None:
    """Convenience one-shot dispatch of a single JSON-RPC *message*.

    Constructs a fresh :class:`MCPServer` and dispatches *message*. Handy for
    unit tests that only need to exercise a single request/response pair; for a
    multi-message conversation reuse one :class:`MCPServer` instance so
    ``initialize`` state carries across calls. The one-shot server is treated
    as already initialized — handshake gating only makes sense across a
    conversation.
    """
    server = MCPServer(provider_factory=provider_factory)
    server._initialized = True
    return await server.handle_message(message)


async def serve_stdio(provider_factory: ProviderFactory | None = None) -> None:
    """Serve the MCP protocol over this process's stdin/stdout until EOF.

    Reconfigures ``sys.stdin`` / ``sys.stdout`` to UTF-8 (the MCP stdio wire
    encoding) when the running interpreter supports it, then drives the
    newline-delimited JSON-RPC loop until stdin closes.

    Args:
        provider_factory: Optional provider factory override (see
            :class:`MCPServer`). Defaults to env-based resolution.
    """
    # MCP stdio framing is UTF-8; force it so a non-UTF-8 locale cannot corrupt
    # multibyte payloads. reconfigure() exists on TextIOWrapper (CPython stdio).
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", newline="")

    server = MCPServer(provider_factory=provider_factory)
    await server.serve(sys.stdin, sys.stdout)


def _tool_success_content(text: str) -> dict[str, Any]:
    """Build a successful MCP ``tools/call`` result payload."""
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error_content(message: str) -> dict[str, Any]:
    """Build an MCP ``tools/call`` *error* result payload (``isError: True``)."""
    return {"content": [{"type": "text", "text": message}], "isError": True}
