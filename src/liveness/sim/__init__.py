"""Part 5's evidence: architecture.md §7.2, recomputed rather than quoted.

Everything here is pure arithmetic over the configuration, so `make sim` needs
no database, no network and no fixtures.  That is the point — a cost argument
nobody can rerun is a cost argument nobody should believe.
"""

from liveness.sim.policies import Outcome, evaluate, flat, hand_tiered, sqrt_rule
from liveness.sim.study import BudgetPoint, Study, render, run
from liveness.sim.workload import concentration, zipf_impressions

__all__ = [
    "BudgetPoint",
    "Outcome",
    "Study",
    "concentration",
    "evaluate",
    "flat",
    "hand_tiered",
    "render",
    "run",
    "sqrt_rule",
    "zipf_impressions",
]
