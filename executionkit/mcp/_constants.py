"""Named constants for the MCP server — no magic numbers in the protocol code.

Groups the JSON-RPC framing tokens, error codes, protocol-version strings, and
tool-argument bounds used by :mod:`executionkit.mcp.server` and
:mod:`executionkit.mcp.tools` so they stay in one auditable place.
"""

from __future__ import annotations

from typing import Final

# ---------------------------------------------------------------------------
# JSON-RPC 2.0 framing
# ---------------------------------------------------------------------------

JSONRPC_VERSION: Final[str] = "2.0"
"""The only ``jsonrpc`` version string this server emits or accepts."""

# ---------------------------------------------------------------------------
# JSON-RPC 2.0 standard error codes
# https://www.jsonrpc.org/specification#error_object
# ---------------------------------------------------------------------------

PARSE_ERROR: Final[int] = -32700
"""Invalid JSON was received (message could not be parsed)."""

INVALID_REQUEST: Final[int] = -32600
"""The JSON sent is not a valid Request object."""

METHOD_NOT_FOUND: Final[int] = -32601
"""The requested method does not exist or is not available."""

INVALID_PARAMS: Final[int] = -32602
"""Invalid method parameter(s)."""

INTERNAL_ERROR: Final[int] = -32603
"""Internal JSON-RPC error."""

# ---------------------------------------------------------------------------
# MCP protocol
# ---------------------------------------------------------------------------

SERVER_NAME: Final[str] = "executionkit"
"""Server name reported in the ``initialize`` result ``serverInfo``."""

PROTOCOL_VERSION: Final[str] = "2025-11-25"
"""MCP protocol version this server implements and prefers.

``2025-11-25`` is the newest *handshake-based* ("legacy", in the spec's own
terminology) revision: it keeps the ``initialize`` / ``notifications/initialized``
lifecycle and the version-negotiation rule unchanged from ``2025-06-18``, and
every feature it added that could touch a tools-only stdio server is optional
or opt-in (tool/prompt icons, the experimental tasks capability, elicitation
and sampling changes that live behind *client* capabilities this server never
requests, and OAuth/Origin rules that apply only to HTTP transports). So this
server genuinely implements it rather than merely claiming it.

When a client requests a protocol version we recognise (see
:data:`SUPPORTED_PROTOCOL_VERSIONS`), the server echoes the client's version;
otherwise it responds with this one, per the MCP version-negotiation rule
(spec: "If the server supports the requested protocol version, it MUST respond
with the same version. Otherwise, the server MUST respond with another protocol
version it supports.").
"""

SUPPORTED_PROTOCOL_VERSIONS: Final[frozenset[str]] = frozenset(
    {
        "2024-11-05",
        "2025-03-26",
        "2025-06-18",
        PROTOCOL_VERSION,
    }
)
"""Handshake versions the server will accept if a client proposes one of them.

Deliberately *not* listed: ``2026-07-28``. An ``initialize`` request can never
name it, because that revision has no ``initialize``. See
:data:`STATELESS_PROTOCOL_VERSION`.
"""

STATELESS_PROTOCOL_VERSION: Final[str] = "2026-07-28"
"""The revision this server also speaks without a handshake (ADR-017).

There is no session: every request names the revision it uses in ``_meta``, so
that key decides how a request is served.
"""

UNSUPPORTED_PROTOCOL_VERSION: Final[int] = -32022
"""A request names a revision that this server does not implement."""

META_PROTOCOL_VERSION: Final[str] = "io.modelcontextprotocol/protocolVersion"
"""``_meta`` key: the revision a request uses. Required by ``2026-07-28``."""

META_CLIENT_CAPABILITIES: Final[str] = "io.modelcontextprotocol/clientCapabilities"
"""``_meta`` key: what the client can do. Required by ``2026-07-28``."""

META_SERVER_INFO: Final[str] = "io.modelcontextprotocol/serverInfo"
"""``_meta`` key: the server's name and version, in each result."""

LIST_TTL_MS: Final[int] = 3_600_000
"""How long a client may reuse a list, in milliseconds.

The tool list is fixed while the process runs, so an hour is a safe hint.
"""

# ---------------------------------------------------------------------------
# Tool-argument bounds (defence-in-depth against runaway MCP callers)
# ---------------------------------------------------------------------------

MIN_CONSENSUS_SAMPLES: Final[int] = 1
"""Lower bound for the ``consensus`` tool's ``n`` argument."""

MAX_CONSENSUS_SAMPLES: Final[int] = 9
"""Upper bound for the ``consensus`` tool's ``n`` argument.

Bounded so a single MCP call cannot fan out an unbounded number of LLM
completions. Callers needing more should use the library API directly.
"""

DEFAULT_CONSENSUS_SAMPLES: Final[int] = 3
"""Default sample count when the ``consensus`` caller omits ``n``."""

MIN_TEMPERATURE: Final[float] = 0.0
"""Lower bound for a tool's ``temperature`` argument."""

MAX_TEMPERATURE: Final[float] = 2.0
"""Upper bound for a tool's ``temperature`` argument."""

MIN_REACT_ROUNDS: Final[int] = 1
"""Lower bound for the ``react_loop`` tool's ``max_rounds`` argument."""

MAX_REACT_ROUNDS: Final[int] = 8
"""Upper bound for the ``react_loop`` tool's ``max_rounds`` argument."""

DEFAULT_REACT_ROUNDS: Final[int] = 5
"""Default round cap when the ``react_loop`` caller omits ``max_rounds``."""

# ---------------------------------------------------------------------------
# Transport concurrency
# ---------------------------------------------------------------------------

DEFAULT_MAX_CONCURRENT_REQUESTS: Final[int] = 16
"""Default upper bound on in-flight request tasks in :meth:`MCPServer.serve`.

Caps concurrent stdio dispatches so a burst of pipelined requests cannot spawn
an unbounded number of tasks while still leaving headroom for fast control
requests (``ping``, ``tools/list``) alongside active ``tools/call`` work.
"""
