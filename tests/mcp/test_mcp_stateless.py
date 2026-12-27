"""The MCP server without a handshake, as revision 2026-07-28 works.

Each request says which revision it uses, so every test starts from a new
server and sends one request.
"""

from __future__ import annotations

from typing import Any

import pytest

from executionkit._mock import MockProvider
from executionkit.mcp.server import MCPServer

REVISION = "2026-07-28"
PREFIX = "io.modelcontextprotocol/"


async def _send(
    method: str,
    params: dict[str, Any] | None = None,
    *,
    version: str = REVISION,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if meta is None:
        meta = {PREFIX + "protocolVersion": version, PREFIX + "clientCapabilities": {}}
    server = MCPServer(provider_factory=lambda: MockProvider(responses=["Paris"]))
    response = await server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": "a",
            "method": method,
            "params": {**(params or {}), "_meta": meta},
        }
    )
    assert response is not None
    assert response["id"] == "a"
    return response


async def test_discover_names_the_revisions_and_capabilities() -> None:
    result = (await _send("server/discover"))["result"]
    assert REVISION in result["supportedVersions"]
    assert result["capabilities"] == {"tools": {}}
    assert result["_meta"][PREFIX + "serverInfo"]["name"] == "executionkit"


async def test_a_tool_runs_without_a_handshake() -> None:
    call = {"name": "consensus", "arguments": {"prompt": "Capital?", "n": 1}}
    result = (await _send("tools/call", call))["result"]
    assert result["isError"] is False
    assert "Paris" in result["content"][0]["text"]


@pytest.mark.parametrize("method", ["server/discover", "tools/list"])
async def test_results_carry_the_required_fields(method: str) -> None:
    result = (await _send(method))["result"]
    assert result["resultType"] == "complete"
    assert isinstance(result["ttlMs"], int) and result["ttlMs"] >= 0
    assert result["cacheScope"] in ("public", "private")


async def test_another_revision_is_refused_with_the_supported_ones() -> None:
    error = (await _send("tools/list", version="2099-01-01"))["error"]
    assert error["code"] == -32022
    assert error["data"]["requested"] == "2099-01-01"
    # A client that also knows the handshake can fall back to it.
    assert {REVISION, "2025-11-25"} <= set(error["data"]["supported"])


async def test_a_request_must_state_the_clients_capabilities() -> None:
    meta = {PREFIX + "protocolVersion": REVISION}
    error = (await _send("tools/list", meta=meta))["error"]
    assert error["code"] == -32602


@pytest.mark.parametrize("method", ["ping", "initialize", "resources/list"])
async def test_methods_outside_the_revision_are_unknown(method: str) -> None:
    assert (await _send(method))["error"]["code"] == -32601


async def test_a_request_without_a_handshake_does_not_open_a_session() -> None:
    """The two kinds of client can share a process without mixing."""
    server = MCPServer(provider_factory=lambda: None)
    meta = {PREFIX + "protocolVersion": REVISION, PREFIX + "clientCapabilities": {}}
    listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    response = await server.handle_message({**listing, "params": {"_meta": meta}})
    assert response is not None and "result" in response
    response = await server.handle_message(listing)
    assert response is not None and "initialize" in response["error"]["message"]


async def test_handshake_results_keep_their_older_shape() -> None:
    server = MCPServer(provider_factory=lambda: None)
    for method in ("initialize", "tools/list"):
        response = await server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
        )
        assert response is not None
        assert not {"resultType", "ttlMs", "_meta"} & set(response["result"])
