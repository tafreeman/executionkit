"""Tests for ``scripts/mutation_scores.py``, which holds mutation scores to a floor."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mutation_scores.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mutation_scores", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mutation = _load()

RESULTS = """\
    pkg.a.x_f__mutmut_1: killed
    pkg.a.x_f__mutmut_2: survived
    pkg.a.xǁKǁm__mutmut_1: timeout
    pkg.b.x_g__mutmut_1: no tests
    pkg.b.x_g__mutmut_2: skipped
    pkg.b.x_g__mutmut_3: killed
"""


def test_scores_are_per_module_and_count_untested_mutants_as_missed() -> None:
    # a: killed and timeout out of 3, cut (not rounded) to one decimal.
    # b: skipped is left out, "no tests" is a miss, so 1 of 2.
    assert mutation.module_scores(RESULTS) == {"pkg.a": 66.6, "pkg.b": 50.0}


def test_an_unfinished_run_has_no_score() -> None:
    with pytest.raises(ValueError, match="not checked"):
        mutation.module_scores("    pkg.a.x_f__mutmut_1: not checked\n")


@pytest.mark.parametrize(
    ("scores", "floors", "problem"),
    [
        ({"a": 80.0}, {"a": 80.0}, None),
        ({"a": 79.9}, {"a": 80.0}, "below its floor"),
        ({"a": 80.0}, {}, "no floor"),
        ({}, {"a": 80.0}, "no results"),
    ],
)
def test_problems(
    scores: dict[str, float], floors: dict[str, float], problem: str | None
) -> None:
    problems = mutation.find_problems(scores, floors)
    if problem is None:
        assert problems == []
    else:
        assert len(problems) == 1
        assert problem in problems[0]


def test_floors_are_only_ever_raised() -> None:
    scores = {"up": 90.5, "same": 80.0, "down": 70.0}
    floors = {"up": 90.0, "same": 80.0, "down": 75.0}
    assert mutation.raised_floors(scores, floors) == {"up": 90.5}


@pytest.mark.parametrize(("floor", "exit_code"), [(66.6, 0), (60, 0), (66.7, 1)])
def test_command_records_scores_and_fails_below_the_floor(
    tmp_path: Path, floor: float, exit_code: int
) -> None:
    results, config = tmp_path / "results.txt", tmp_path / "pyproject.toml"
    results.write_text("\n".join(RESULTS.splitlines()[:3]), encoding="utf-8")
    config.write_text(f'[tool.mutation-floors]\n"pkg.a" = {floor}\n', encoding="utf-8")

    code = mutation.main(
        [str(results), "--config", str(config), "--out", str(tmp_path / "out")]
    )

    assert code == exit_code
    assert json.loads(
        (tmp_path / "out" / "scores.json").read_text(encoding="utf-8")
    ) == {"pkg.a": 66.6}
    assert "66.6" in (tmp_path / "out" / "report.md").read_text(encoding="utf-8")
    raise_note = tmp_path / "out" / "raise-floors.md"
    assert raise_note.exists() is (floor == 60)
    if raise_note.exists():
        assert '"pkg.a" = 66.6' in raise_note.read_text(encoding="utf-8")
