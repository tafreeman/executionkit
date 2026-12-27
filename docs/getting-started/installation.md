# Installation

ExecutionKit requires Python 3.11 or newer, and CI tests Python 3.11, 3.12, and
3.13 on both Linux and Windows.

## Create an environment

A virtual environment keeps ExecutionKit and any extras you add separate from the
other Python packages on your machine:

```bash
python -m venv .venv
source .venv/bin/activate          # PowerShell: .\.venv\Scripts\Activate.ps1
```

## Install the base package

```bash
python -m pip install executionkit
```

The base installation has no required third-party dependencies, and `Provider`
uses the standard-library `urllib` transport.

Once the install finishes, check that Python can import the package:

```bash
python -c "import executionkit; print(executionkit.__version__)"
```

## Optional extras

Each extra adds one capability, so install only the ones your application uses:

| Extra | Install command | Adds |
|---|---|---|
| `httpx` | `python -m pip install "executionkit[httpx]"` | An async HTTP client with connection pooling. `Provider` uses it automatically when installed. |
| `jsonschema` | `python -m pip install "executionkit[jsonschema]"` | Full JSON Schema validation for `react_loop()` tool arguments. |
| `otel` | `python -m pip install "executionkit[otel]"` | The OpenTelemetry API used by the package's span helpers. |
| `claude` | `python -m pip install "executionkit[claude]"` | `ClaudeAgentProvider`, a transport authenticated by a Claude subscription sign-in instead of an API key. Added in 0.4.0. Also needs the Claude Code CLI on `PATH`. See [the integration guide](../integrations/claude-agent-sdk.md). |
| `docs` | `python -m pip install "executionkit[docs]"` | MkDocs, the Material theme, Mermaid, and mkdocstrings. |
| `dev` | `python -m pip install "executionkit[dev]"` | Test, lint, type-check, coverage, build, and Bandit tools. |

Without the `jsonschema` extra, tool schemas that use features outside the
built-in top-level subset fail closed before the tool runs.

The `otel` extra installs only the OpenTelemetry API, so exporting spans also
requires an OpenTelemetry SDK and exporter in your application.

## Install the latest `main`

`pip install executionkit` installs the latest PyPI release. `main` can include
unreleased changes (see "Unreleased" in the changelog). To install that branch
instead, run:

```bash
python -m pip install "git+https://github.com/tafreeman/executionkit.git"
```

## Install from a checkout

```bash
git clone https://github.com/tafreeman/executionkit.git
cd executionkit
python -m pip install -e ".[dev,docs]" pip-audit
```

This installs the package in editable mode, so your edits take effect without
reinstalling. Before you send a change, see [Contributing](../contributing.md) for
the checks to run.

## Next

- [Quick start](quickstart.md)
- [Provider setup](providers.md)
- [Pattern selection](../patterns/index.md)
