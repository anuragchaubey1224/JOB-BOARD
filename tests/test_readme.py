"""The README's quoted numbers, checked against what the code produces.

A README is the easiest documentation to let rot, and the numbers in this one
are the whole argument — a stale table is worse than no table, because a
reader has no way to tell. So the claims that can be recomputed, are.
"""

from __future__ import annotations

import pathlib
import re

from liveness.config import load_settings
from liveness.sim.study import render, run

README = pathlib.Path(__file__).resolve().parents[1] / "README.md"
MAKEFILE = pathlib.Path(__file__).resolve().parents[1] / "Makefile"


def test_the_quoted_sim_table_is_what_make_sim_prints() -> None:
    """The three-row budget comparison in the README is the core cost claim.
    If the config changes and nobody reruns `make sim`, this fails rather than
    letting the README quietly lie."""
    settings = load_settings()
    produced = "\n".join(render(run(settings), settings))

    rows = re.findall(
        r"^\s+(\d\.\d{4})\s+(\d+\.\d+%)\s+(\d+\.\d+%)\s+(\d+\.\d+x)\s*$",
        README.read_text(),
        re.MULTILINE,
    )
    assert len(rows) == 3, "the README should quote three budget rows"
    for budget, flat, sqrt_rule, gain in rows:
        line = next((ln for ln in produced.splitlines() if ln.strip().startswith(budget)), None)
        assert line is not None, f"make sim no longer produces a row for {budget}"
        assert flat in line and sqrt_rule in line and gain in line, (
            f"README row {budget} says {flat}/{sqrt_rule}/{gain}; make sim now says {line.strip()}"
        )


def test_every_command_the_readme_advertises_exists() -> None:
    """A README that tells somebody to run a target that was renamed is how a
    first impression gets spent on a stack trace."""
    targets = set(re.findall(r"^([a-z-]+):.*?##", MAKEFILE.read_text(), re.MULTILINE))
    advertised = set(re.findall(r"\bmake ([a-z-]+)\b", README.read_text()))
    assert advertised <= targets, f"README names missing targets: {sorted(advertised - targets)}"


def test_the_one_command_promise_is_make_demo() -> None:
    """The top of the README promises one command from a clean checkout. It
    has to be a target that starts what it needs, not one that assumes a
    database is already up."""
    body = MAKEFILE.read_text()
    demo = body[body.index("\ndemo:") :].split("\n\n")[0]
    assert "$(MAKE)" in demo and " up" in demo, "make demo must start its own dependencies"
    assert "liveness demo" in demo
