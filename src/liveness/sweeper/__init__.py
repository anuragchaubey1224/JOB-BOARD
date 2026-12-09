"""Part 6 — the loop that actually spends the budget.

Claim a batch with `SKIP LOCKED`, spend through the source's token bucket,
probe, write the verdict, and set `next_check_at` from Part 5.  Nothing is
decided here; the sweeper's whole job is ordering and restraint.

The invariant it exists to protect: **a probe that fails produces UNCERTAIN,
never CLOSED.**  Asymmetric error costs (§2) are only real if that holds on
the paths taken when a source is unwell — which is exactly when the most
listings take them at once.
"""

from liveness.sweeper.plan import SourcePlan, plan_source
from liveness.sweeper.sweeper import (
    DEFAULT_BATCH,
    DEFAULT_LEASE_S,
    Sweeper,
    SweepResult,
)

__all__ = [
    "DEFAULT_BATCH",
    "DEFAULT_LEASE_S",
    "SourcePlan",
    "SweepResult",
    "Sweeper",
    "plan_source",
]
