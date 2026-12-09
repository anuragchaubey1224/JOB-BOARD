"""The layering rule, as a test.

Build plan §1 states one rule: dependencies point inward only.  A rule written
in a document decays; a rule that fails the build does not.  This walks the AST
of every module under `src/liveness` and checks what it imports.

Two claims in `architecture.md` depend on this holding:

* the rollup precedence (§4.3) is a pure function, so its truth table is a unit
  test — true only while `domain` imports nothing of ours;
* the sqrt-rule (§7.2) is reproducible with no database running — true only
  while `scheduler` cannot reach a DSN.

A new package under `src/liveness` must be declared in `ALLOWED` below, so
adding one is a decision about its dependencies rather than an accident.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "liveness"

#: layer -> the layers it may import.  Packages not yet built are skipped.
ALLOWED: dict[str, set[str]] = {
    # part 0
    "config": set(),
    # part 1 — pure, zero IO
    "domain": set(),
    # part 2 — takes a pool and a client; the composition root reads config,
    # the store never does
    "store": {"domain"},
    # part 3
    "gate": {"domain", "store"},
    # part 4 — pure except for the network client it is handed
    "probes": {"domain"},
    # part 5 — pure math; must not reach config or any store
    "scheduler": {"domain"},
    # part 6
    "sweeper": {"domain", "store", "probes", "scheduler", "config"},
    # part 7
    # Part 7 reschedules what it probes (§5.6 "clicks subsidise the sweep"),
    # so it needs the same interval rule the sweeper uses — sharing it is the
    # point, duplicating it would be the bug.
    "preflight": {"domain", "store", "probes", "scheduler", "config"},
    # part 9
    "adapters": {"domain", "store"},
    # part 10 — pure arithmetic over counts the store supplies
    "metrics": set(),
    # part 10 — the demo is an entry point, like __main__: it wires the real
    # system together and replaces exactly one seam, the network.
    "demo": {
        "adapters",
        "config",
        "domain",
        "gate",
        "metrics",
        "preflight",
        "probes",
        "scheduler",
        "sim",
        "store",
        "sweeper",
    },
    # part 5 / 10
    "sim": {"domain", "scheduler", "config"},
    # part 8 — wiring only
    "api": {
        "domain",
        "store",
        "gate",
        "probes",
        "scheduler",
        "preflight",
        "sweeper",
        "config",
    },
}

#: the composition root: the one place allowed to see everything.
ROOT_MODULES = {"__init__", "__main__"}

#: nothing may import these — they are entry points, not libraries.
TERMINAL = {"api"}


def _layer_of(path: Path) -> str:
    rel = path.relative_to(SRC)
    if len(rel.parts) == 1:
        stem = rel.stem
        return "_root" if stem in ROOT_MODULES else stem
    return rel.parts[0]


def _module_of(path: Path) -> str:
    rel = path.relative_to(SRC.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _imported_layers(path: Path) -> set[str]:
    """Layers of `liveness.*` imported by this file, absolute and relative."""
    tree = ast.parse(path.read_text(), filename=str(path))
    package = _module_of(path).rsplit(".", 1)[0] if path.stem != "__init__" else _module_of(path)
    found: set[str] = set()

    def record(dotted: str) -> None:
        parts = dotted.split(".")
        if parts and parts[0] == "liveness" and len(parts) > 1:
            found.add(parts[1])

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                record(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
                dotted = ".".join(base + ([node.module] if node.module else []))
            else:
                dotted = node.module or ""
            record(dotted)
    return found


def _source_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py"))


def test_every_package_declares_its_dependencies() -> None:
    """A new package is a decision, not an accident."""
    packages = {p.name for p in SRC.iterdir() if p.is_dir() and not p.name.startswith("_")}
    undeclared = packages - ALLOWED.keys()
    assert not undeclared, (
        f"packages under src/liveness with no entry in ALLOWED: {sorted(undeclared)}. "
        "Add one stating what it may import."
    )


@pytest.mark.parametrize("path", _source_files(), ids=lambda p: str(p.name))
def test_imports_point_inward(path: Path) -> None:
    layer = _layer_of(path)
    if layer == "_root":
        return  # the composition root may see everything

    allowed = ALLOWED.get(layer)
    assert allowed is not None, f"{path} is in undeclared layer '{layer}'"

    violations = _imported_layers(path) - allowed - {layer}
    assert not violations, (
        f"{_module_of(path)} imports {sorted(violations)}, "
        f"but layer '{layer}' may only import {sorted(allowed) or ['nothing']}"
    )


def test_pure_layers_cannot_reach_configuration() -> None:
    """Stated separately because it is the claim most easily lost.

    `domain`, `probes` and `scheduler` take their numbers as arguments.  If any
    of them imports `config`, then a pure function can reach a database URL and
    'testable without Postgres' stops being true.

    `store` is included for a different reason: it holds a connection, not a
    DSN.  Deciding *where* to connect is the composition root's job, and a
    store that could read configuration would be a store that could quietly
    connect somewhere else than the caller believed.
    """
    for layer in ("domain", "probes", "scheduler", "store"):
        assert "config" not in ALLOWED[layer]
        for path in SRC.rglob(f"{layer}/**/*.py"):
            assert "config" not in _imported_layers(path), f"{_module_of(path)} imports config"


def test_nothing_imports_the_entry_points() -> None:
    for path in _source_files():
        if _layer_of(path) in TERMINAL | {"_root"}:
            continue
        assert not (_imported_layers(path) & TERMINAL), f"{_module_of(path)} imports an entry point"
