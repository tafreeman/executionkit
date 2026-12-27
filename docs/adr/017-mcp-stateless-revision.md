# ADR-017: Serve MCP revision 2026-07-28 next to the handshake

- Status: Accepted
- Date: 2026-12-27
- Amends: [ADR-012](012-stdlib-mcp-server.md), which stopped at `2025-11-25`

## Context

[Revision `2026-07-28`](https://modelcontextprotocol.io/specification/2026-07-28/changelog)
of the Model Context Protocol removes the `initialize` handshake. Each request
names its own version and the client's capabilities in `_meta`, and a server must
answer `server/discover`. ADR-012 left this revision out and asked for a separate
record.

A client that supports both kinds of server already works with ours, because it
falls back to the handshake. A client that supports only `2026-07-28` cannot use
the server at all. The question is whether that client is worth the code.

For a stdio server with only tools, the cost is small. There is no HTTP, session
or change notification to support, and the tool handlers do not change. The part
that differs is one method of about 60 lines and a few constants, with nothing beyond
the standard library.

## Decision

Serve both. A request whose `_meta` names a protocol version is answered on its
own, by the rules of `2026-07-28`:

- `server/discover`, `tools/list` and `tools/call` are the only methods.
- Another version gets error `-32022` with the versions we support, including the
  handshake ones, so a client can fall back.
- Results carry `resultType` and the server's name and version. Lists also carry a
  one-hour cache hint, because the tool list never changes while the process runs.

Every other request follows the handshake rules from ADR-012, unchanged. The
server remembers nothing from a request without a handshake, so it does not open a
session for the ones that need it.

The base install stays free of dependencies, as ADR-004 requires.

## Consequences

- Clients that support only `2026-07-28` can now use the server.
- The two sets of rules share the tool handlers, so a tool behaves the same either
  way.
- We have two eras to keep working until the handshake revisions are retired.
- The server never asks for client input, so it does not use that part of the
  revision.

## Rejected alternatives

- **Stay on the handshake.** It costs nothing today, but clients that drop the
  handshake would lose the server.
- **Use the official SDK.** Version 2 supports both eras, but it needs a web server
  stack that a four-method stdio server does not use.
