"""The OpenAI examples run against whichever model the reader configures."""

from __future__ import annotations

import runpy
from pathlib import Path
from typing import Any, NoReturn

import pytest

import executionkit

_EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
_OPENAI_EXAMPLES = sorted(
    path
    for path in _EXAMPLES.glob("*.py")
    if "OPENAI_API_KEY" in path.read_text(encoding="utf-8")
)


class _ProviderBuiltError(Exception):
    """Stops an example once it has built its provider, before any request."""


def test_openai_examples_are_discovered() -> None:
    assert _OPENAI_EXAMPLES


@pytest.mark.parametrize("path", _OPENAI_EXAMPLES, ids=lambda path: path.stem)
def test_openai_example_takes_its_model_from_the_environment(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model name written into an example breaks when the vendor retires it."""
    built: dict[str, Any] = {}

    def record(**kwargs: Any) -> NoReturn:
        built.update(kwargs)
        raise _ProviderBuiltError

    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setenv("OPENAI_MODEL", "model-from-env")
    monkeypatch.setattr(executionkit, "Provider", record)

    with pytest.raises(_ProviderBuiltError):
        runpy.run_path(str(path), run_name="__main__")

    assert built["model"] == "model-from-env"
