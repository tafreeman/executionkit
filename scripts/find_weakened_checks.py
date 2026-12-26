"""List the ways a pull request weakens this repository's own checks.

Compares two git revisions and reports lowered floors, loosened tool settings,
new test skips, new inline exemptions, and edits to workflows or other check
configuration. ``.github/workflows/weakened-checks.yml`` runs it on every pull
request. Standard library only, so it runs without installing the project.
"""

from __future__ import annotations

import argparse
import ast
import io
import os
import re
import subprocess
import tokenize
import tomllib
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

WORKFLOW_DIRS = (".github/workflows/", ".github/actions/")
#: Files whose every edit is reported. The tool-named ones win over pyproject.toml.
CHECK_CONFIG = frozenset(
    {
        ".bandit",
        ".coveragerc",
        ".mypy.ini",
        ".pytest.ini",
        ".ruff.toml",
        "mypy.ini",
        "pytest.ini",
        "ruff.toml",
        "setup.cfg",
        "tox.ini",
        ".archify/analysis-baseline.json",
        ".archify/analysis.config.json",
        ".gitleaks.toml",
        ".gitleaksignore",
        ".pre-commit-config.yaml",
        "scripts/check_doc_facts.py",
        "scripts/check_lock_parity.py",
        "scripts/find_weakened_checks.py",
    }
)
TOOLS = frozenset({"bandit", "coverage", "mypy", "pytest", "ruff"})
#: Lists that limit a tool to their entries, so starting one means less is checked.
ONLY_KEYS = frozenset({"include", "tests"})
SKIP_NAMES = frozenset(
    {
        "expectedFailure",
        "importorskip",
        "skip",
        "skipIf",
        "skipUnless",
        "skipif",
        "xfail",
    }
)
SKIP_OWNERS = frozenset({"mark", "pytest", "unittest"})

_FLOOR_KEY = re.compile(r"fail_under|floor")
_EXEMPT_KEY = re.compile(
    r"ignore|exclude|omit|disable|(?<!dis)allow_|filterwarnings|^skips$"
)
#: mypy flags that `strict = true` turns on, or that only ever add checks.
_STRICT_KEY = re.compile(r"^(disallow_|warn_|check_|strict|no_implicit_|extra_checks)")
_EXEMPT_COMMENT = re.compile(r"#\s*(noqa|ruff:\s*noqa|gitleaks:allow)")
#: mypy, coverage and bandit check only the package, so these exempt nothing elsewhere.
_PACKAGE_DIR = "executionkit/"
_PACKAGE_EXEMPT_COMMENT = re.compile(
    r"#\s*(type:\s*ignore|mypy:|pragma:\s*no (cover|branch)|nosec)"
)
_ACTION_VERSION = re.compile(r"(uses:\s*[^@\s]+)@\S+(\s*#.*)?")
_REASON = re.compile(
    r"^[ \t]*weakened check:[ \t]*(\S.*?)[ \t]*\r?$", re.IGNORECASE | re.MULTILINE
)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_PLACEHOLDER = "<reason>"

Setting = tuple[tuple[str, ...], Any]


def find_weakenings(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """Describe each weakened check, given the changed files' old and new text."""
    return [
        *_project_findings(
            before.get("pyproject.toml", ""), after.get("pyproject.toml", "")
        ),
        *_python_findings(before, after),
        *_config_findings(before, after),
    ]


def find_reason(body: str) -> str | None:
    """Return the text after ``Weakened check:`` in a pull-request description."""
    match = _REASON.search(_HTML_COMMENT.sub("", body))
    if match is None or match[1] == _PLACEHOLDER:
        return None
    return match[1]


def _settings(value: Any, path: tuple[str, ...] = ()) -> Iterator[Setting]:
    """Flatten TOML to ``(key path, scalar)`` pairs; list items share one path."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _settings(child, (*path, key))
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, dict) and "module" in child:
                yield from _override_settings(child, path)
            else:
                yield from _settings(child, path)
    else:
        yield path, value


def _override_settings(
    override: Mapping[str, Any], path: tuple[str, ...]
) -> Iterator[Setting]:
    """Put the module in each setting's path, so a setting that moves shows."""
    modules = override["module"]
    settings = {key: value for key, value in override.items() if key != "module"}
    for module in [modules] if isinstance(modules, str) else modules:
        yield from _settings(settings, (*path, module))


def _project_findings(before: str, after: str) -> Iterator[str]:
    old = [item for item in _settings(tomllib.loads(before)) if item[0][0] == "tool"]
    new = [item for item in _settings(tomllib.loads(after)) if item[0][0] == "tool"]
    new_values = dict(new)
    for path, value in old:
        if _is_floor(path, value):
            current = new_values.get(path)
            if current is None:
                yield f"Floor removed: `{_name(path)}` was {value}"
            elif current < value:
                yield f"Floor lowered: `{_name(path)}` goes from {value} to {current}"
    # Any new entry in a mypy override counts, whether the setting or the module is new.
    old_paths, new_paths = {path for path, _ in old}, {path for path, _ in new}
    for path, value in (Counter(new) - Counter(old)).elements():
        limits = path[-1] in ONLY_KEYS and path not in old_paths
        if path[1] in TOOLS and (limits or _adds_exemption(path, value)):
            yield f"Exemption added in pyproject.toml: `{_name(path)}` gains `{value}`"
    for path, value in (Counter(old) - Counter(new)).elements():
        limits = path[-1] in ONLY_KEYS and path in new_paths
        if path[1] in TOOLS and (limits or _drops_check(path, value)):
            yield f"Check removed in pyproject.toml: `{_name(path)}` loses `{value}`"


def _name(path: tuple[str, ...]) -> str:
    return ".".join(path)


def _is_floor(path: tuple[str, ...], value: Any) -> bool:
    is_number = isinstance(value, int | float) and not isinstance(value, bool)
    return is_number and any(_FLOOR_KEY.search(part) for part in path)


def _adds_exemption(path: tuple[str, ...], value: Any) -> bool:
    if value is False:
        return path[1] == "mypy" and bool(_STRICT_KEY.search(path[-1]))
    return (
        "overrides" in path
        or any(_EXEMPT_KEY.search(part) for part in path)
        or (
            path[-1] == "addopts"
            and bool(
                re.search(
                    r"--(ignore|deselect|no-cov|cov-fail-under)|(^|\s)-[km]", str(value)
                )
            )
        )
    )


def _drops_check(path: tuple[str, ...], value: Any) -> bool:
    """A lint rule left ``select``, or a strictness flag is no longer true."""
    if path[-1] in {"select", "extend-select"}:
        return True
    if value is not True or _EXEMPT_KEY.search(path[-1]):
        return False
    return "overrides" not in path or bool(_STRICT_KEY.search(path[-1]))


def _python_findings(
    before: Mapping[str, str], after: Mapping[str, str]
) -> Iterator[str]:
    old: Counter[tuple[str, str]] = Counter()
    for path, text in before.items():
        old.update((kind, key) for kind, key, _, _ in _markers(path, text))
    for path, text in after.items():
        for kind, key, line, number in _markers(path, text):
            if old[kind, key] > 0:
                old[kind, key] -= 1
            else:
                yield f"{kind}: `{path}:{number}` `{line}`"


def _markers(path: str, text: str) -> Iterator[tuple[str, str, str, int]]:
    """Yield ``(kind, identity, source line, line number)`` for each skip and exemption.

    The identity decides whether a marker is new. A comment is its own identity,
    so editing or moving the code it sits on does not count as a new exemption. A
    skip is identified by its condition and by whether it covers a test, a class or
    the module, so widening either one does count.
    """
    if not path.endswith(".py"):
        return
    try:
        tree = ast.parse(text)
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (SyntaxError, tokenize.TokenError):
        yield "Python file could not be read", path, "syntax error", 1
        return
    in_package = path.startswith(_PACKAGE_DIR)
    lines = text.splitlines()
    calls = {
        id(node.func): node for node in ast.walk(tree) if isinstance(node, ast.Call)
    }
    scopes = _wide_scopes(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in SKIP_NAMES:
            owner = node.value
            name = (
                owner.attr
                if isinstance(owner, ast.Attribute)
                else getattr(owner, "id", "")
            )
            if name in SKIP_OWNERS:
                line = lines[node.lineno - 1].strip()
                identity = (
                    f"{scopes.get(id(node), 'test')} {_skip_identity(node, calls)}"
                )
                yield "Test skip added", identity, line, node.lineno
    aliases = _skip_names(tree)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Name)
            and node.id in aliases
            and isinstance(node.ctx, ast.Load)
        ):
            line = lines[node.lineno - 1].strip()
            yield (
                "Test skip added",
                f"{scopes.get(id(node), 'test')} {_skip_identity(node, calls)}",
                line,
                node.lineno,
            )
    for token in tokens:
        if token.type == tokenize.COMMENT and (
            _EXEMPT_COMMENT.search(token.string)
            or (in_package and _PACKAGE_EXEMPT_COMMENT.search(token.string))
        ):
            yield "Exemption added", token.string, token.line.strip(), token.start[0]


def _skip_names(tree: ast.Module) -> set[str]:
    """Skips a module uses by a bare name: assigned to it, or imported as it."""
    imported = {
        name.asname or name.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module in {"pytest", "unittest"}
        for name in node.names
        if name.name in SKIP_NAMES
    }
    return imported | {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(n, ast.Attribute) and n.attr in SKIP_NAMES
            for n in ast.walk(node.value)
        )
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _wide_scopes(tree: ast.Module) -> dict[int, str]:
    """Map nodes in class decorators and class or module assignments to that scope."""
    scopes: dict[int, str] = {}
    for owner in ast.walk(tree):
        if isinstance(owner, ast.ClassDef | ast.Module):
            marked: list[ast.AST] = [n for n in owner.body if isinstance(n, ast.Assign)]
            if isinstance(owner, ast.ClassDef):
                marked += owner.decorator_list
            scope = "class" if isinstance(owner, ast.ClassDef) else "module"
            scopes.update(
                (id(node), scope) for mark in marked for node in ast.walk(mark)
            )
    return scopes


def _skip_identity(marker: ast.expr, calls: Mapping[int, ast.Call]) -> str:
    """The skip and its arguments, without the free-text ``reason``."""
    call = calls.get(id(marker))
    if call is None:
        return ast.unparse(marker)
    arguments = [ast.unparse(argument) for argument in call.args]
    arguments += [ast.unparse(k) for k in call.keywords if k.arg != "reason"]
    return f"{ast.unparse(marker)}({', '.join(arguments)})"


def _config_findings(
    before: Mapping[str, str], after: Mapping[str, str]
) -> Iterator[str]:
    for path in sorted({*before, *after}):
        old, new = before.get(path), after.get(path)
        if path.startswith(WORKFLOW_DIRS):
            # A pinned action moving to a new version is routine and has its own review.
            if _without_action_versions(old) != _without_action_versions(new):
                yield f"Workflow {_change(old, new)}: `{path}`"
        elif path in CHECK_CONFIG and old != new:
            yield f"Check configuration {_change(old, new)}: `{path}`"


def _without_action_versions(text: str | None) -> str | None:
    return None if text is None else _ACTION_VERSION.sub(r"\1", text)


def _change(old: str | None, new: str | None) -> str:
    if old is None:
        return "added"
    return "deleted" if new is None else "edited"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout


def _is_relevant(path: str) -> bool:
    return (
        path.endswith(".py")
        or path == "pyproject.toml"
        or path in CHECK_CONFIG
        or path.startswith(WORKFLOW_DIRS)
    )


def _changed_files(base: str, head: str) -> tuple[dict[str, str], dict[str, str]]:
    before: dict[str, str] = {}
    after: dict[str, str] = {}
    fields = _git("diff", "--name-status", "--no-renames", "-z", base, head).split("\0")
    for status, path in zip(fields[::2], fields[1::2], strict=False):
        if not _is_relevant(path):
            continue
        if status != "A":
            before[path] = _git("show", f"{base}:{path}")
        if status != "D":
            after[path] = _git("show", f"{head}:{path}")
    return before, after


def _report(findings: Sequence[str], reason: str | None) -> str:
    if not findings:
        return "This pull request no longer weakens a check.\n"
    ask = (
        f"Reason given: {reason}"
        if reason
        else "Please say why: add a line to the pull request description that starts "
        f"with `Weakened check:`, for example `Weakened check: {_PLACEHOLDER}`."
    )
    items = "\n".join(f"- {finding}" for finding in findings)
    return f"This pull request may weaken a check:\n\n{items}\n\n{ask}\n"


def main(argv: Sequence[str] | None = None) -> None:
    """Compare two revisions; write a Markdown report and GitHub step outputs."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)

    findings = find_weakenings(*_changed_files(args.base, args.head))
    reason = find_reason(os.environ.get("PR_BODY", ""))
    args.report.write_text(_report(findings, reason), encoding="utf-8")
    with args.output.open("a", encoding="utf-8") as output:
        output.write(f"weakened={str(bool(findings)).lower()}\n")
        output.write(f"reason={str(reason is not None).lower()}\n")


if __name__ == "__main__":
    main()
