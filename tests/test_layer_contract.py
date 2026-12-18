"""Enforce the package layer contract: imports flow strictly downward.

Layers, lowest first (``docs/architecture.md`` has the prose version):

    kernel        shared vocabulary: types, errors, cost, observability, the
                  provider contract
    providers     concrete transports and test doubles
    engine        provider-agnostic mechanics (retry, voting, parsing)
    patterns      the reasoning patterns
    facade        ``executionkit/__init__.py``, ``Kit`` and the orchestration
                  helpers
    integrations  opt-in subpackages: ``mcp`` and ``batches``

A module may import from its own layer or from the layers ``ALLOWED_EDGES``
lists for it, and from nothing above. The scan is static (``ast``) and counts
every import, including those under ``if TYPE_CHECKING:`` and inside
functions, because a type-only upward edge is still a cycle in the design.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import pytest

PACKAGE: Final = "executionkit"
PACKAGE_DIR: Final = Path(__file__).resolve().parents[1] / PACKAGE
ARCHIFY_CONFIG: Final = PACKAGE_DIR.parent / ".archify" / "analysis.config.json"

# Lowest layer first. A member is a module name relative to the package; it
# covers that module and its submodules. "" is the package root, matched exactly.
LAYERS: Final[dict[str, tuple[str, ...]]] = {
    "kernel": (
        "types",
        "errors",
        "cost",
        "observability",
        "telemetry",
        "approval",
        "_constants",
        "protocols",
        "_redaction",
    ),
    "providers": ("provider", "_http_transport", "_sse_stream", "claude_sdk", "_mock"),
    "engine": ("engine",),
    "patterns": ("patterns",),
    "facade": ("", "kit", "compose", "routing", "planning", "workflow", "evals"),
    "integrations": ("mcp", "batches"),
}

ALLOWED_EDGES: Final[dict[str, frozenset[str]]] = {
    "kernel": frozenset(),
    "providers": frozenset({"kernel"}),
    "engine": frozenset({"kernel"}),
    "patterns": frozenset({"engine", "kernel"}),
    "facade": frozenset({"patterns", "engine", "providers", "kernel"}),
    "integrations": frozenset({"facade", "patterns", "engine", "providers", "kernel"}),
}

# (importer, imported) pairs that point upward on purpose, each with its reason.
# A stale entry fails ``test_allowlist_has_no_stale_entries``, so removing the
# code removes the exception.
ALLOWED_UPWARD: Final[dict[tuple[str, str], str]] = {
    (PACKAGE, f"{PACKAGE}.batches"): (
        "PEP 562 __getattr__ shim re-exporting the old top-level batch names "
        "lazily; ADR-014 introduced it, and it is removed in 0.6.0"
    ),
}


@dataclass(frozen=True)
class Edge:
    """One import of a package module by another."""

    importer: str
    imported: str
    line: int


@dataclass(frozen=True)
class Violation:
    """An edge that points to a layer its importer may not reach."""

    edge: Edge
    importer_layer: str
    imported_layer: str

    def __str__(self) -> str:
        return (
            f"{self.edge.importer}:{self.edge.line} ({self.importer_layer}) "
            f"imports {self.edge.imported} ({self.imported_layer})"
        )


def layers_of(module: str) -> list[str]:
    """Return every layer that claims *module* (exactly one when well-formed)."""
    found: list[str] = []
    for layer, members in LAYERS.items():
        for member in members:
            prefix = f"{PACKAGE}.{member}" if member else PACKAGE
            if module == prefix or (member and module.startswith(f"{prefix}.")):
                found.append(layer)
                break
    return found


def module_name(path: Path, package_dir: Path) -> str:
    parts = list(path.relative_to(package_dir.parent).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def discover(package_dir: Path) -> dict[str, Path]:
    """Map every module name under *package_dir* to its file."""
    return {
        module_name(path, package_dir): path
        for path in sorted(package_dir.rglob("*.py"))
        if "__pycache__" not in path.parts
    }


def _in_package(name: str) -> bool:
    return name == PACKAGE or name.startswith(f"{PACKAGE}.")


def _resolve_from(
    node: ast.ImportFrom, importer: str, is_package: bool, known: set[str]
) -> list[str]:
    if node.level:
        package = importer.split(".") if is_package else importer.split(".")[:-1]
        base_parts = package[: len(package) - (node.level - 1)]
        if node.module:
            base_parts = [*base_parts, node.module]
        base = ".".join(base_parts)
    else:
        base = node.module or ""
    targets = []
    for alias in node.names:
        submodule = f"{base}.{alias.name}"
        targets.append(submodule if submodule in known else base)
    return targets


def _is_import_module_call(node: ast.Call) -> bool:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name == "import_module"


def edges_of(module: str, path: Path, known: set[str]) -> list[Edge]:
    """Return the package-internal imports of one module, at any nesting depth."""
    is_package = path.name == "__init__.py"
    found: list[Edge] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        targets: list[str] = []
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            targets = _resolve_from(node, module, is_package, known)
        elif isinstance(node, ast.Call) and _is_import_module_call(node):
            first = node.args[0] if node.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                targets = [first.value]
        line = getattr(node, "lineno", 0)
        found.extend(
            Edge(module, target, line) for target in targets if _in_package(target)
        )
    return found


def collect_edges(package_dir: Path) -> list[Edge]:
    modules = discover(package_dir)
    known = set(modules)
    return [
        edge
        for module, path in modules.items()
        for edge in edges_of(module, path, known)
    ]


def upward_violations(edges: list[Edge]) -> list[Violation]:
    """Return the edges that leave the importer's layer for a forbidden one."""
    found: list[Violation] = []
    for edge in edges:
        importer_layers = layers_of(edge.importer)
        imported_layers = layers_of(edge.imported)
        if len(importer_layers) != 1 or len(imported_layers) != 1:
            continue  # reported by the coverage test, not as an edge
        source, target = importer_layers[0], imported_layers[0]
        if source != target and target not in ALLOWED_EDGES[source]:
            found.append(Violation(edge, source, target))
    return found


def _unexplained(violations: list[Violation]) -> list[Violation]:
    return [
        v
        for v in violations
        if (v.edge.importer, v.edge.imported) not in ALLOWED_UPWARD
    ]


def test_every_module_is_in_exactly_one_layer() -> None:
    claims = {name: layers_of(name) for name in discover(PACKAGE_DIR)}
    unmapped = sorted(name for name, layers in claims.items() if not layers)
    doubled = sorted(name for name, layers in claims.items() if len(layers) > 1)
    assert not unmapped, f"modules in no layer; add them to LAYERS: {unmapped}"
    assert not doubled, f"modules in several layers: {doubled}"


def test_layer_members_exist() -> None:
    modules = set(discover(PACKAGE_DIR))
    missing = [
        f"{layer}: {member}"
        for layer, members in LAYERS.items()
        for member in members
        if (f"{PACKAGE}.{member}" if member else PACKAGE) not in modules
    ]
    assert not missing, f"LAYERS names modules that do not exist: {missing}"


def test_imports_only_flow_down_the_layers() -> None:
    violations = _unexplained(upward_violations(collect_edges(PACKAGE_DIR)))
    assert not violations, "layer contract broken:\n" + "\n".join(
        f"  {v}" for v in violations
    )


def test_allowlist_has_no_stale_entries() -> None:
    live = {
        (v.edge.importer, v.edge.imported)
        for v in upward_violations(collect_edges(PACKAGE_DIR))
    }
    stale = sorted(set(ALLOWED_UPWARD) - live)
    assert not stale, f"ALLOWED_UPWARD entries no longer needed; remove them: {stale}"


_KERNEL_TO_PROVIDER: Final[dict[str, str]] = {
    "from_import": "from executionkit.provider import Provider\n",
    "type_checking_only": (
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from executionkit.provider import Provider\n"
    ),
    "function_local": "def f():\n    from executionkit.provider import Provider\n",
    "relative": "from . import provider\n",
    "relative_from": "from .provider import Provider\n",
    "plain_import": "import executionkit.provider\n",
    "import_module": (
        "import importlib\nimportlib.import_module('executionkit.provider')\n"
    ),
}


def _write_package(root: Path, files: dict[str, str]) -> Path:
    package_dir = root / PACKAGE
    for relative, source in files.items():
        target = package_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    return package_dir


@pytest.mark.parametrize(
    "source", _KERNEL_TO_PROVIDER.values(), ids=list(_KERNEL_TO_PROVIDER)
)
def test_checker_flags_a_kernel_import_of_providers(
    tmp_path: Path, source: str
) -> None:
    package_dir = _write_package(
        tmp_path,
        {"__init__.py": "", "provider.py": "", "types.py": source},
    )
    found = _unexplained(upward_violations(collect_edges(package_dir)))
    assert [(v.importer_layer, v.imported_layer) for v in found] == [
        ("kernel", "providers")
    ]
    assert found[0].edge.importer == f"{PACKAGE}.types"


def test_checker_allows_downward_and_same_layer_imports(tmp_path: Path) -> None:
    package_dir = _write_package(
        tmp_path,
        {
            "__init__.py": "from executionkit.patterns.consensus import consensus\n",
            "types.py": "",
            "errors.py": "from executionkit.types import X\n",
            "engine/__init__.py": "",
            "engine/retry.py": "from executionkit.errors import E\nfrom . import x\n",
            "patterns/__init__.py": "",
            "patterns/consensus.py": "from executionkit.engine.retry import R\n",
        },
    )
    assert upward_violations(collect_edges(package_dir)) == []


def test_checker_resolves_from_import_of_a_submodule(tmp_path: Path) -> None:
    package_dir = _write_package(
        tmp_path,
        {
            "__init__.py": "",
            "provider.py": "",
            "errors.py": "from executionkit import provider\n",
        },
    )
    found = upward_violations(collect_edges(package_dir))
    assert [v.edge.imported for v in found] == [f"{PACKAGE}.provider"]


def test_checker_flags_a_lower_layer_importing_the_package_root(
    tmp_path: Path,
) -> None:
    package_dir = _write_package(
        tmp_path,
        {
            "__init__.py": "",
            "engine/__init__.py": "",
            "engine/retry.py": "from executionkit import Kit\n",
        },
    )
    found = upward_violations(collect_edges(package_dir))
    assert [(v.importer_layer, v.imported_layer) for v in found] == [
        ("engine", "facade")
    ]


def _config_layer_of(path: str, groups: dict[str, list[str]]) -> list[str]:
    """Return every config group whose globs match *path* (POSIX, repo-relative)."""
    found: list[str] = []
    for group, globs in groups.items():
        for glob in globs:
            hit = path.startswith(glob[:-2]) if glob.endswith("/**") else path == glob
            if hit:
                found.append(group)
                break
    return found


def test_archify_config_matches_the_layers() -> None:
    """``.archify/analysis.config.json`` draws the same layers this test enforces.

    Archify reads the config for its architecture view. Without this check the
    two maps drift, and the analysis reports a layer the code does not have.
    """
    config = json.loads(ARCHIFY_CONFIG.read_text(encoding="utf-8"))
    groups: dict[str, list[str]] = config["modules"]["groups"]
    assert config["boundaries"]["layers"] == groups
    assert list(groups) == list(LAYERS)
    unsupported = [
        glob
        for globs in groups.values()
        for glob in globs
        if "*" in glob.removesuffix("/**")
    ]
    assert not unsupported, f"use exact paths or dir/** globs only: {unsupported}"

    repo = PACKAGE_DIR.parent
    mismatched = []
    for name, path in discover(PACKAGE_DIR).items():
        expected = layers_of(name)
        actual = _config_layer_of(path.relative_to(repo).as_posix(), groups)
        if actual != expected:
            mismatched.append(f"{name}: LAYERS {expected}, config {actual}")
    assert not mismatched, "config groups differ from LAYERS:\n" + "\n".join(mismatched)

    rules = {
        rule["from"]: frozenset(rule["allow"]) for rule in config["boundaries"]["rules"]
    }
    assert rules == ALLOWED_EDGES
