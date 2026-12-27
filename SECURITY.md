# Security Policy

## Supported versions

| Version | Security fixes |
|---|---|
| 0.5.x | Yes |
| 0.4.x and earlier | No |

Upgrade to the newest release before you report a defect, because it may
already be fixed there.

## Report a vulnerability

Do not open a public issue for a suspected vulnerability. Send the report to the
maintainer through
[GitHub private security advisories](https://github.com/tafreeman/executionkit/security/advisories/new)
instead.

Include:

- the affected version or commit;
- the smallest reproducible example;
- the security impact;
- any conditions required to trigger the issue; and
- a suggested fix, if you have one.

Do not include working credentials, private endpoint URLs, or unrelated user
data.

## Security model

ExecutionKit runs inside the caller's Python process, where it sends prompts to
a configured model endpoint and may run async Python tools that the caller
registers. The package does not isolate the process, authenticate end users, or
authorize application-level actions, so those controls stay with your application.

The main trust boundaries are:

1. caller code to the configured model endpoint;
2. model output to parser and pattern code;
3. model-requested arguments to registered tools;
4. caller-owned callbacks for traces, approvals, checkpoints, and evaluators;
   and
5. serialized state returned to caller-owned storage.

## Credentials and provider responses

- Pass credentials through environment variables or a secret manager.
- `Provider.__repr__` masks its configured `api_key`.
- Library-owned provider error messages apply best-effort credential-pattern
  redaction, which is not a substitute for safe logging.
- `LLMResponse.raw` contains the unmodified provider payload. ExecutionKit does
  not log it, but caller code must redact it before logging or tracing.
- Trace callbacks are caller-owned, so review the payload before forwarding it to
  a third-party telemetry service.
- `Provider` accepts both HTTP and HTTPS URLs so that local endpoints work. Use
  HTTPS for remote endpoints, and enforce any host allowlist in the calling
  application.

Avoid logging environment dumps, request headers, raw exception objects from
custom transports, tool arguments, or complete model transcripts.

## Model output

Treat every model response as untrusted input, including one that parsed and passed
validation.

- `structured()` parses JSON and can run a caller-supplied validator, but a
  parsed value is not automatically safe or authorized.
- The default `refine_loop()` evaluator uses delimiters and truncation to
  reduce prompt-injection risk, but it is still an LLM-based evaluator, not a
  security control.
- Token counts reported by the provider are range-checked before they enter the
  budget accounting.
- Do not call `eval()`, `exec()`, or a shell with model-generated text.

Use deterministic application checks for permissions, money movement, data
access, and other high-impact decisions.

## Tool execution

`react_loop()` validates the model-to-tool boundary, but registered tools are
normal Python callables with the permissions of the current process.

The loop:

- rejects duplicate tool names before the first provider call;
- checks arguments with a built-in JSON Schema subset;
- fails closed on unsupported schema features unless the `jsonschema` extra is
  installed;
- limits rounds and tool calls per round;
- applies a timeout to each tool call;
- truncates tool observations; and
- returns only an exception type to the model when a tool raises.

The caller must still:

- validate domain rules inside each tool;
- authenticate and authorize the current user;
- set time, size, and rate limits appropriate for the operation;
- use `ApprovalGate` before side effects that require review; and
- isolate untrusted tool implementations in another process or container.

Approval callbacks and tool code can themselves fail or leak data, so treat them
as application code, not as a package sandbox.

## Checkpoints and serialization

`WorkflowCheckpoint.to_dict()` returns plain Python data, but step outputs may
contain caller-defined objects. Validate checkpoint contents before
serializing them, and do not load untrusted pickle data.

The caller is responsible for checkpoint confidentiality, integrity, retention,
and access control.

## Dependencies and releases

The base package has no required third-party runtime dependencies, although
optional extras and development tools still need normal vulnerability
management.

Repository checks include Bandit, `pip-audit` against `requirements.lock`,
CodeQL, Dependabot updates, Gitleaks secret scanning in CI and in pre-commit
hooks, private-key detection in pre-commit hooks, actionlint and zizmor on
workflow changes, and PyPI trusted publishing for releases. Until 2027-01-11,
actionlint and zizmor findings only warn. These checks reduce risk, but they do
not prove that the package is free of vulnerabilities.
