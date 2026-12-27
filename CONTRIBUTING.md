# Contributing to ExecutionKit

Keep each change small enough to review, add tests when behavior changes, and
update the documentation when a public contract changes.

## Set up the repository

Clone the repository, create a virtual environment, and install the package in
editable mode with the `dev` and `docs` extras, which supply the tools that the
checks below need:

```bash
git clone https://github.com/tafreeman/executionkit.git
cd executionkit
python -m venv .venv
source .venv/bin/activate          # PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,docs]" pip-audit
python -c "import executionkit; print(executionkit.__version__)"
```

## Run the required checks

Before you open a pull request, run all of these checks from the repository root:

```bash
python -m ruff check executionkit tests scripts
python -m ruff format --check executionkit tests scripts
python -m mypy --strict executionkit
python scripts/check_doc_facts.py
python scripts/check_lock_parity.py
python -m pytest -q
python -m bandit -r executionkit -c pyproject.toml
python -m pip_audit --requirement requirements.lock
python -m mkdocs build --strict
```

`pytest` enforces branch coverage through `pyproject.toml` and fails below 80
percent. That gate covers the whole package, so focused test runs are helpful while
you develop, but only the full suite checks it.

Tests marked `live` are skipped unless `EXECUTIONKIT_LIVE_EVAL=1` is set. For an
explicit no-network run, deselect them:

```bash
python -m pytest -m "not live" -q
```

CI also runs checks that this list leaves out, including these two:

- When a pull request changes a workflow, actionlint and zizmor lint the
  workflow files. Findings only warn until 2027-01-11, and from that date they
  fail the job.
- Once a month, `mutmut` plants small bugs in the modules listed under
  `[tool.mutmut]` in `pyproject.toml` and counts how many the tests catch. The
  job fails below the floor in `[tool.mutation-floors]`, and it never runs on a
  pull request.

## Optional pre-commit hooks

The hooks catch formatting problems and committed secrets before CI does, so
installing them saves you a failed run:

```bash
python -m pip install pre-commit
pre-commit install
pre-commit run --all-files    # run them by hand
```

They run Ruff, Ruff formatting, mypy, private-key detection, merge-marker checks,
whitespace fixes, and Gitleaks, but they do not replace the full checks above.

## Testing rules

- Use `MockProvider` for unit tests that need model responses.
- Keep required tests offline and repeatable.
- Mark real-endpoint tests with `@pytest.mark.live`.
- Add a regression test for every fixed defect.
- Test error behavior and accounting, not only successful return values.
- When changing an optional integration, test both the installed and
  not-installed paths where practical.

`MockProvider` returns the responses you give it in order and is part of the public
test surface, so you can use it in tests like this:

```python
from executionkit import MockProvider

provider = MockProvider(responses=["first response", "second response"])
```

## Code rules

- Add type annotations to public and internal function signatures.
- Keep `mypy --strict` clean.
- Do not mutate frozen result objects, and create a new value instead. A frozen
  dataclass blocks field reassignment but does not make nested
  caller-supplied objects immutable.
- Use named constants or configuration fields for behavior that callers may
  need to tune.
- Keep provider-independent behavior outside the concrete `Provider` class.
- Do not add a required runtime dependency without revisiting
  [ADR-004](https://tafreeman.github.io/executionkit/adr/004-zero-runtime-dependencies/).

## Architecture boundaries

ExecutionKit is an in-process library, so do not add dashboards, persistent
schedulers, retrieval storage, a native provider-adapter matrix, or multi-agent
coordination. Those belong in the calling application or in a higher-level runtime.

Read the [architecture guide](https://tafreeman.github.io/executionkit/architecture/)
before changing a boundary between modules.

## Documentation rules

Update the documentation in the same change when you alter any of the following:

- a public import, signature, default, return value, metadata key, or exception;
- an environment variable or install extra;
- a command, workflow, or release step;
- provider compatibility or a security boundary; or
- the package scope.

Write for an engineer who has not read the implementation. Define each term
before you use it, connect each fact to the reason for it, and state the limits
of a feature next to what it can do.

`CONTRIBUTING.md`, `SECURITY.md`, and `CHANGELOG.md` are the sources for their
pages on the documentation site. Edit the root file rather than the small
include file under `docs/`.

`python scripts/check_doc_facts.py` compares public exports, pattern pages,
tracked pages, navigation, root-file includes, Python examples, and the
architecture module map with the source tree, and the strict MkDocs build checks
links and anchors.

## Commits and pull requests

Give each commit a short Conventional Commit subject, like these examples:

```text
feat(patterns): add bounded sampling mode
fix(workflow): reject duplicate step names
docs(api): document checkpoint resume
```

A pull request should explain:

1. the problem;
2. the behavior after the change;
3. compatibility or security effects; and
4. the exact commands used to verify it.

Avoid mixing unrelated cleanup into the same pull request.

Add a line that starts with `Weakened check:` and states the reason when the
change lowers a floor, skips a test, adds an exemption such as `# noqa`, or edits
a workflow or other check configuration. CI identifies these pull requests,
applies the `weakens-check` label, and comments with what it found. Pull requests
from forks get the job summary only. Until 2027-01-11 a missing reason only warns,
and from that date it fails the job.

## Security

Read the [security policy](https://github.com/tafreeman/executionkit/blob/main/SECURITY.md)
before changing HTTP handling, credential handling, tool execution, prompt
construction, serialization, subprocess use, or release workflows.

Do not commit credentials or realistic-looking placeholder secrets. Examples must
read credentials from environment variables. Do not weaken a security check with a
broad suppression. Instead, document the specific false positive and keep the
suppression as narrow as possible.

## Release changes

Do not edit
[CHANGELOG.md](https://github.com/tafreeman/executionkit/blob/main/CHANGELOG.md)
in a feature PR: concurrent PRs all conflicted on its `Unreleased` section.
Give the PR a clear `type(scope): subject` title and call out behavior changes,
migration steps, and new failure modes in its description. Release notes are
generated from those titles (`.github/release.yml`), and the changelog is
written once, when a release is cut.

The release workflow publishes through PyPI trusted publishing, so do not add API
tokens to the workflow or repository.

## Questions

Open a [GitHub issue](https://github.com/tafreeman/executionkit/issues) for
usage questions, defects, or proposed changes. Report vulnerabilities only
through the private channel in the
[security policy](https://github.com/tafreeman/executionkit/blob/main/SECURITY.md).
