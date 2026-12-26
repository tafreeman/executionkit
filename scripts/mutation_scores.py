"""Score each module from ``mutmut results --all true`` and hold it to its floor.

Floors live in ``[tool.mutation-floors]`` in ``pyproject.toml``. The exit code is
1 when a module scores below its floor, has no floor, or has a floor but no
results. ``.github/workflows/mutation.yml`` runs this monthly.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

#: A mutant that hangs the tests was noticed, so a timeout counts as caught.
CAUGHT = frozenset({"killed", "timeout"})
#: Statuses mutmut leaves behind when a run stops early.
UNFINISHED = frozenset({"not checked", "check was interrupted by user"})


def module_scores(results: str) -> dict[str, float]:
    """Percentage of mutants caught in each module, cut to one decimal place."""
    by_module: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for line in results.splitlines():
        mutant, separator, status = line.strip().rpartition(": ")
        if not separator:
            continue
        if status in UNFINISHED:
            raise ValueError(f"the mutation run did not finish: {mutant} is {status!r}")
        if status != "skipped":
            by_module[mutant.rpartition(".")[0]][status] += 1
    return {
        # Cut, not rounded: a floor copied from a rounded-up score could never be met.
        module: math.floor(1000 * sum(counts[s] for s in CAUGHT) / counts.total()) / 10
        for module, counts in sorted(by_module.items())
    }


def find_problems(
    scores: Mapping[str, float], floors: Mapping[str, float]
) -> list[str]:
    """Describe every module that fails its floor or cannot be compared with one."""
    problems = []
    for module in sorted({*scores, *floors}):
        if module not in floors:
            problems.append(f"{module} scored {scores[module]} but has no floor")
        elif module not in scores:
            problems.append(f"{module} has a floor but no results")
        elif scores[module] < floors[module]:
            problems.append(
                f"{module} scored {scores[module]}, below its floor {floors[module]}"
            )
    return problems


def raised_floors(
    scores: Mapping[str, float], floors: Mapping[str, float]
) -> dict[str, float]:
    """New floors for the modules that beat theirs. A floor is never lowered."""
    return {
        module: scores[module]
        for module, floor in floors.items()
        if module in scores and scores[module] > floor
    }


def _report(
    scores: Mapping[str, float], floors: Mapping[str, float], problems: Sequence[str]
) -> str:
    rows = [
        f"| `{m}` | {score} | {floors.get(m, 'none')} |" for m, score in scores.items()
    ]
    table = ["| Module | Score (%) | Floor (%) |", "|---|---|---|", *rows]
    return "\n".join([*table, "", *(f"- {problem}" for problem in problems)]) + "\n"


def _raise_note(raised: Mapping[str, float]) -> str:
    lines = "\n".join(f'"{module}" = {floor}' for module, floor in raised.items())
    return (
        "These modules beat their mutation floor. To keep the gain, set these lines "
        "under `[tool.mutation-floors]` in `pyproject.toml`:\n\n"
        f"```toml\n{lines}\n```\n"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Write the scores, a Markdown report and any floors to raise; return 0 or 1."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "results", type=Path, help="output of `mutmut results --all true`"
    )
    parser.add_argument("--config", type=Path, default=Path("pyproject.toml"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    scores = module_scores(args.results.read_text(encoding="utf-8"))
    config = tomllib.loads(args.config.read_text(encoding="utf-8"))
    floors: dict[str, float] = config["tool"]["mutation-floors"]
    problems = find_problems(scores, floors)

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "scores.json").write_text(
        json.dumps(scores, indent=2) + "\n", encoding="utf-8"
    )
    (args.out / "report.md").write_text(
        _report(scores, floors, problems), encoding="utf-8"
    )
    raised = raised_floors(scores, floors)
    if raised:
        (args.out / "raise-floors.md").write_text(_raise_note(raised), encoding="utf-8")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
