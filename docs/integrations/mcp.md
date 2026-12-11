# MCP server

ExecutionKit includes a small Model Context Protocol server implemented with
the Python standard library.

## Start it

Configure the backing OpenAI-compatible endpoint:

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

The process reads newline-delimited JSON-RPC 2.0 from standard input and writes
responses to standard output. Configure an MCP client to launch the command;
do not type interactive prompts into the process.

The server can start without provider variables. `initialize` and `tools/list`
still work, while `tools/call` returns a structured error explaining the
missing configuration.

## Exposed tools

| Tool | Inputs | Limits |
|---|---|---|
| `consensus` | `prompt`, optional `n`, `strategy`, `temperature` | `n` is clamped to 1 through 9. |
| `react_loop` | `prompt`, optional `max_rounds` | Rounds are clamped to 1 through 8. Tools inside the loop are fixed. |

The MCP `react_loop` can use only the built-in calculator and echo tools. MCP
callers cannot register Python functions.

The calculator parses arithmetic with an AST allowlist. It does not call
`eval()`.

## Protocol scope

The server supports the `tools` capability over stdio. It does not advertise:

- resources;
- prompts;
- sampling;
- HTTP, SSE, or Streamable HTTP transport; or
- caller-defined tool registration.

### Protocol revisions

The server recognizes MCP protocol revisions `2024-11-05`, `2025-03-26`,
`2025-06-18`, and `2025-11-25`, and prefers `2025-11-25`. A client that
proposes one of those gets it echoed back. Any other proposal is answered with
`2025-11-25`.

!!! note "New in 0.4.0: 2025-11-25 preference"
    0.3.0 preferred `2025-06-18`. 0.4.0 added `2025-11-25` and made it the
    preferred revision. `2025-06-18` is still recognized.

These are the handshake-based revisions, built on `initialize` plus
`notifications/initialized`. The server does **not** implement revision
`2026-07-28` or later. That revision removed the handshake and requires a
`server/discover` RPC and per-request versioning, none of which exist here, so
the server does not accept it. A `2026-07-28` client still falls back safely:
it probes with `server/discover`, the server answers with a JSON-RPC error and
refuses `tools/call` until `initialize` succeeds, and the client treats that
as a handshake-era server.

JSON-RPC parse, request, method, and parameter errors use the standard error
codes. Tool execution failures use MCP tool results with `isError: true`.

## Client configuration shape

MCP clients use different configuration files. The process definition has this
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

Use the Python executable from the environment where ExecutionKit is
installed.

## Security boundary

The server intentionally exposes a smaller surface than the library API:

- no remote transport is opened;
- no arbitrary Python tool is accepted over the protocol;
- numeric tool arguments are bounded; and
- provider configuration comes from the server process environment.

The backing model still receives prompts supplied by the MCP client. Apply
normal endpoint access controls and logging rules.

## Related

- [ADR-012](../adr/012-stdlib-mcp-server.md)
- [Provider setup](../getting-started/providers.md)
- [Security](../security.md)
