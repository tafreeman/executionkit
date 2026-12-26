"""Tests for ``scripts/find_weakened_checks.py``, the pull-request check on checks."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "find_weakened_checks.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("find_weakened_checks", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checks = _load()


def _pyproject(body: str) -> dict[str, str]:
    return {"pyproject.toml": body}


@pytest.mark.parametrize(
    ("before", "after", "flagged"),
    [
        (
            "[tool.coverage.report]\nfail_under = 90",
            "[tool.coverage.report]\nfail_under = 85",
            True,
        ),
        ("[tool.coverage.report]\nfail_under = 90", "[tool.coverage.report]\n", True),
        (
            "[tool.coverage.report]\nfail_under = 90",
            "[tool.coverage.report]\nfail_under = 91",
            False,
        ),
        (
            '[tool.mutation-floors]\n"a.py" = 70.5',
            '[tool.mutation-floors]\n"a.py" = 70.4',
            True,
        ),
        ("[tool.ruff]\nline-length = 100", "[tool.ruff]\nline-length = 90", False),
    ],
)
def test_lowered_or_removed_floors_are_flagged(
    before: str, after: str, flagged: bool
) -> None:
    findings = checks.find_weakenings(_pyproject(before), _pyproject(after))
    assert bool(findings) is flagged
    assert all("floor" in finding.lower() for finding in findings)


@pytest.mark.parametrize(
    ("before", "after", "flagged"),
    [
        (
            '[tool.ruff.lint]\nselect = ["E", "S"]',
            '[tool.ruff.lint]\nselect = ["E"]',
            True,
        ),
        (
            '[tool.ruff.lint]\nselect = ["E"]',
            '[tool.ruff.lint]\nselect = ["E", "S"]',
            False,
        ),
        ("[tool.ruff.lint]", '[tool.ruff.lint]\nignore = ["E501"]', True),
        (
            '[tool.ruff.lint.per-file-ignores]\n"a.py" = ["S101"]',
            '[tool.ruff.lint.per-file-ignores]\n"a.py" = ["S101", "S105"]',
            True,
        ),
        ('[tool.ruff.lint]\nignore = ["E501"]', "[tool.ruff.lint]", False),
        ("[tool.coverage.run]", '[tool.coverage.run]\nomit = ["src/x.py"]', True),
        (
            "[tool.coverage.run]\nbranch = true",
            "[tool.coverage.run]\nbranch = false",
            True,
        ),
        ("[tool.mypy]\nstrict = true", "[tool.mypy]", True),
        # `strict = true` turns this on, so setting it to false relaxes it.
        (
            "[tool.mypy]\nstrict = true",
            "[tool.mypy]\nstrict = true\ndisallow_untyped_defs = false",
            True,
        ),
        ("[tool.mypy]", "[tool.mypy]\ndisallow_untyped_defs = true", False),
        (
            '[[tool.mypy.overrides]]\nmodule = ["a.*"]\nignore_missing_imports = true',
            '[[tool.mypy.overrides]]\nmodule = ["a.*", "b.*"]\n'
            "ignore_missing_imports = true",
            True,
        ),
        # The setting moves to another module while every value in the file stays.
        (
            '[[tool.mypy.overrides]]\nmodule = "a.*"\nignore_missing_imports = true\n'
            '[[tool.mypy.overrides]]\nmodule = "b.*"\nignore_missing_imports = false',
            '[[tool.mypy.overrides]]\nmodule = "a.*"\nignore_missing_imports = false\n'
            '[[tool.mypy.overrides]]\nmodule = "b.*"\nignore_missing_imports = true',
            True,
        ),
        (
            '[tool.pytest.ini_options]\naddopts = "-q"',
            '[tool.pytest.ini_options]\naddopts = "-q --ignore=tests/unit"',
            True,
        ),
        # A command-line floor overrides `fail_under`.
        (
            '[tool.pytest.ini_options]\naddopts = "-q"',
            '[tool.pytest.ini_options]\naddopts = "-q --cov-fail-under=0"',
            True,
        ),
        (
            '[tool.pytest.ini_options]\naddopts = "-q"',
            "[tool.pytest.ini_options]\naddopts = \"-q -m 'not slow'\"",
            True,
        ),
        ("[tool.bandit]", '[tool.bandit]\nskips = ["B101"]', True),
        # This list limits the tool to its entries, so starting or shortening it counts.
        ("[tool.bandit]", '[tool.bandit]\ntests = ["B102"]', True),
        (
            '[tool.bandit]\ntests = ["B102", "B103"]',
            '[tool.bandit]\ntests = ["B102"]',
            True,
        ),
        (
            '[tool.bandit]\ntests = ["B102"]',
            '[tool.bandit]\ntests = ["B102", "B103"]',
            False,
        ),
        ('[tool.bandit]\ntests = ["B102"]', "[tool.bandit]", False),
        (
            '[[tool.mypy.overrides]]\nmodule = "a.*"\nwarn_unreachable = true',
            "[tool.mypy]",
            True,
        ),
        (
            '[[tool.mypy.overrides]]\nmodule = "a.*"\nignore_errors = true',
            "[tool.mypy]",
            False,
        ),
        ("[tool.mypy]\nignore_missing_imports = true", "[tool.mypy]", False),
        ('[project]\nversion = "1"', '[project]\nversion = "2"', False),
    ],
)
def test_loosened_tool_settings_are_flagged(
    before: str, after: str, flagged: bool
) -> None:
    assert (
        bool(checks.find_weakenings(_pyproject(before), _pyproject(after))) is flagged
    )


@pytest.mark.parametrize(
    "line",
    [
        "@pytest.mark.skip(reason='later')",
        "@pytest.mark.skipif(True, reason='later')",
        "@pytest.mark.xfail",
        "@unittest.skip('later')",
    ],
)
def test_added_skip_decorators_are_flagged(line: str) -> None:
    before = {"tests/test_a.py": "def test_a():\n    pass\n"}
    after = {"tests/test_a.py": f"{line}\ndef test_a():\n    pass\n"}
    (finding,) = checks.find_weakenings(before, after)
    assert "tests/test_a.py" in finding
    assert "skip" in finding.lower()


@pytest.mark.parametrize(
    "line",
    ["pytest.skip('later')", "pytest.importorskip('docker')", "pytest.xfail('later')"],
)
def test_added_skip_calls_are_flagged(line: str) -> None:
    after = {"tests/test_a.py": f"def test_a():\n    {line}\n"}
    assert len(checks.find_weakenings({}, after)) == 1


def test_a_broader_condition_on_an_existing_skip_is_flagged() -> None:
    source = (
        "import pytest\n\nonly = pytest.mark.skipif(\n"
        '    {condition},\n    reason="{reason}",\n)\n'
    )
    before = {"tests/test_a.py": source.format(condition="1 > 2", reason="a")}
    broader = {"tests/test_a.py": source.format(condition="True", reason="a")}
    reworded = {"tests/test_a.py": source.format(condition="1 > 2", reason="b")}
    assert len(checks.find_weakenings(before, broader)) == 1
    assert checks.find_weakenings(before, reworded) == []


def test_a_skip_argument_that_changes_name_only_is_flagged() -> None:
    def source(argument: str) -> str:
        return f"@pytest.mark.xfail({argument}=False)\ndef test_a() -> None: ...\n"

    before = {"tests/test_a.py": source("condition")}
    after = {"tests/test_a.py": source("run")}
    assert len(checks.find_weakenings(before, after)) == 1


def test_using_an_existing_skip_marker_on_another_test_is_flagged() -> None:
    def source(second: str) -> str:
        return (
            "needs_git = pytest.mark.skipif(True, reason='x')\n"
            "@needs_git\ndef test_a() -> None: ...\n"
            f"{second}def test_b() -> None: ...\n"
        )

    before = {"tests/test_a.py": source("")}
    after = {"tests/test_a.py": source("@needs_git\n")}
    assert len(checks.find_weakenings(before, after)) == 1
    assert checks.find_weakenings(after, before) == []


def test_a_skip_imported_by_name_is_flagged() -> None:
    source = "from unittest import skip as off\n{}def test_a() -> None: ...\n"
    before = {"tests/test_a.py": source.format("")}
    after = {"tests/test_a.py": source.format("@off('later')\n")}
    assert len(checks.find_weakenings(before, after)) == 1


def test_moving_an_existing_skip_to_the_whole_module_is_flagged() -> None:
    skip = "pytest.mark.skipif(True, reason='x')"
    tests = "def test_a() -> None: ...\ndef test_b() -> None: ...\n"
    before = {"tests/test_a.py": f"import pytest\n@{skip}\n{tests}"}
    after = {"tests/test_a.py": f"import pytest\npytestmark = {skip}\n{tests}"}
    findings = checks.find_weakenings(before, after)
    assert any(finding.startswith("Test skip added") for finding in findings)


@pytest.mark.parametrize(
    "comment",
    [
        "# noqa: S603",
        "# type: ignore[arg-type]",
        "# pragma: no cover",
        "# nosec",
        "# gitleaks:allow",
    ],
)
def test_added_exemption_comments_are_flagged(comment: str) -> None:
    before = {"executionkit/a.py": "x = 1\n"}
    after = {"executionkit/a.py": f"x = 1  {comment}\n"}
    (finding,) = checks.find_weakenings(before, after)
    assert "executionkit/a.py" in finding
    assert "exemption" in finding.lower()


@pytest.mark.parametrize(
    ("comment", "flagged"),
    [
        ("# noqa: S603", True),
        ("# gitleaks:allow", True),
        ("# type: ignore[arg-type]", False),
        ("# pragma: no cover", False),
        ("# nosec", False),
    ],
)
def test_exemptions_outside_the_package_count_only_where_a_check_reads_them(
    comment: str, flagged: bool
) -> None:
    after = {"tests/test_a.py": f"x = 1  {comment}\n"}
    assert bool(checks.find_weakenings({}, after)) is flagged


def test_text_inside_strings_is_not_flagged() -> None:
    after = {"tests/test_a.py": 'x = "@pytest.mark.skip  # noqa"\n'}
    assert checks.find_weakenings({}, after) == []


def test_moving_or_removing_an_exemption_is_not_flagged() -> None:
    line = "x = 1  # noqa: S603\n"
    assert checks.find_weakenings({"a.py": line}, {"b.py": line}) == []
    assert checks.find_weakenings({"a.py": line}, {"a.py": "x = 1\n"}) == []


def test_editing_a_line_that_already_has_the_exemption_is_not_flagged() -> None:
    before = {"a.py": "x = f(1)  # noqa: S603\n"}
    assert checks.find_weakenings(before, {"a.py": "x = f(2)  # noqa: S603\n"}) == []
    assert (
        len(checks.find_weakenings(before, {"a.py": "x = f(1)  # noqa: S603, S607\n"}))
        == 1
    )


def test_a_python_file_that_does_not_parse_is_reported_not_ignored() -> None:
    (finding,) = checks.find_weakenings({}, {"tests/test_a.py": "def broken(:\n"})
    assert "could not be read" in finding


WORKFLOW = ".github/workflows/ci.yml"


def test_workflow_edits_are_flagged_but_action_version_bumps_are_not() -> None:
    before = {
        WORKFLOW: "steps:\n  - uses: actions/checkout@aaa  # v7\n  - run: pytest\n"
    }
    bumped = {
        WORKFLOW: "steps:\n  - uses: actions/checkout@bbb  # v8\n  - run: pytest\n"
    }
    edited = {WORKFLOW: "steps:\n  - uses: actions/checkout@aaa  # v7\n"}
    assert checks.find_weakenings(before, bumped) == []
    assert len(checks.find_weakenings(before, edited)) == 1
    assert len(checks.find_weakenings(before, {})) == 1
    assert len(checks.find_weakenings({}, before)) == 1


@pytest.mark.parametrize(
    "path",
    [
        ".gitleaks.toml",
        "pytest.ini",
        ".pre-commit-config.yaml",
        "scripts/check_lock_parity.py",
    ],
)
def test_edits_to_other_check_configuration_are_flagged(path: str) -> None:
    assert len(checks.find_weakenings({path: "a"}, {path: "b"})) == 1


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("Summary\n\nWeakened check: the floor was wrong\n", "the floor was wrong"),
        ("weakened check:   ok because x\r\n", "ok because x"),
        ("Weakened check:\nnext line", None),
        ("Weakened check: <reason>", None),
        ("<!-- Weakened check: hidden -->", None),
        ("", None),
    ],
)
def test_reason_is_read_from_the_description(body: str, reason: str | None) -> None:
    assert checks.find_reason(body) == reason


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    return subprocess.run(
        ["git", *identity, *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_command_reports_a_lowered_coverage_floor_between_two_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _git(tmp_path, "init", "-q")
    for floor in (90, 80):
        (tmp_path / "pyproject.toml").write_text(
            f"[tool.coverage.report]\nfail_under = {floor}\n", encoding="utf-8"
        )
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", str(floor))
    report, output = tmp_path / "report.md", tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PR_BODY", "no reason here")

    checks.main(["HEAD^1", "HEAD", "--report", str(report), "--output", str(output)])

    assert "from 90 to 80" in report.read_text(encoding="utf-8")
    assert "Weakened check:" in report.read_text(encoding="utf-8")
    assert output.read_text(encoding="utf-8").splitlines() == [
        "weakened=true",
        "reason=false",
    ]
