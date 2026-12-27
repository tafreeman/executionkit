# MCP server

ExecutionKit includes a small Model Context Protocol (MCP) server, implemented with
the Python standard library, so an MCP client can call `consensus` and a restricted
`react_loop` without writing any Python.

## Start it

Configure the OpenAI-compatible endpoint that will handle the server's model
requests:

=== "macOS or Linux"

    ```bash
    export EXECUTIONKIT_BASE_URL="http://localhost:11434/v1"
    export EXECUTIONKIT_MODEL="<installed-model>"
    export EXECUTIONKIT_API_KEY=""
    python -m executionkit.mcp
    ```

=== "PowerShell"

    ```powershell
    $env:EXECUTIONKIT_BASE_URL = "http://localhost:11434/v1"
    $env:EXECUTIONKIT_MODEL = "<installed-model>"
    $env:EXECUTIONKIT_API_KEY = ""
    python -m executionkit.mcp
    ```

The process reads newline-delimited JSON-RPC 2.0 messages from standard input
and writes its responses to standard output. Configure an MCP client to launch
the command, and do not type interactive prompts into the process.

The server can also start without the provider environment variables. In that
case, `initialize` and `tools/list` still work, while `tools/call` returns a
structured error that explains the missing configuration, so you can confirm that
the client connects before you set up an endpoint.

## Exposed tools

| Tool | Inputs | Limits |
|---|---|---|
| `consensus` | `prompt`, optional `n`, `strategy`, `temperature` | `n` must be 1 through 9 and defaults to 3. `temperature` must be 0 through 2. |
| `react_loop` | `prompt`, optional `max_rounds` | `max_rounds` must be 1 through 8 and defaults to 5. Tools inside the loop are fixed. |

A value outside these limits is not adjusted. Instead, the call returns a tool result
with `isError: true` that names the allowed range.

The MCP `react_loop` can use only the built-in calculator and echo tools, and MCP
callers cannot register Python functions. The calculator parses arithmetic
expressions with an abstract syntax tree (AST) allowlist, and it does not call
`eval()`.

## Protocol scope

The server supports the `tools` capability over stdio (standard input and output),
and it does not advertise:

- resources;
- prompts;
- sampling;
- HTTP, SSE, or Streamable HTTP transport; or
- caller-defined tool registration.

### Protocol revisions

The server recognizes MCP protocol revisions `2024-11-05`, `2025-03-26`,
`2025-06-18`, and `2025-11-25`, and it prefers `2025-11-25`. When a client
proposes one of those revisions, the server echoes it back, and it answers any
other proposal with `2025-11-25`.

!!! note "New in 0.4.0: 2025-11-25 preference"
    0.3.0 preferred `2025-06-18`, and 0.4.0 added `2025-11-25` and made it the
    preferred revision. `2025-06-18` is still recognized.

These are the handshake-based revisions, which are built on `initialize` plus
`notifications/initialized`. The server does **not** implement revision
`2026-07-28` or later. That revision removed the handshake and requires a
`server/discover` RPC and per-request versioning, none of which exist here, so
the server does not accept it. A `2026-07-28` client still falls back safely,
because it probes with `server/discover`, the server answers with a JSON-RPC error
and refuses `tools/call` until `initialize` succeeds, and the client treats that
response as coming from a handshake-era server.

JSON-RPC parse, request, method, and parameter errors use the standard error codes,
while tool execution failures use MCP tool results with `isError: true`.

## Client configuration shape

MCP clients use different configuration files, but the process definition has this
general shape:

```json
{
  "command": "python",
  "args": ["-m", "executionkit.mcp"],
  "env": {
    "EXECUTIONKIT_BASE_URL": "http://localhost:11434/v1",
    "EXECUTIONKIT_MODEL": "<installed-model>",
    "EXECUTIONKIT_API_KEY": ""
  }
}
```

Set the command to the Python executable from the environment where ExecutionKit
is installed, so that the server can import the package.

## Security boundary

The server intentionally exposes a smaller surface than the library API, which
limits what a client can make it do:

- no remote transport is opened;
- no arbitrary Python tool is accepted over the protocol;
- numeric tool arguments are bounded; and
- provider configuration comes from the server process environment.

The backing model still receives the prompts that the MCP client supplies, so apply
your normal endpoint access controls and logging rules.

## Related

- [ADR-012](../adr/012-stdlib-mcp-server.md)
- [Provider setup](../getting-started/providers.md)
- [Security](../security.md)
