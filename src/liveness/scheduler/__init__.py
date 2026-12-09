"""Part 5 — when to check, and in what order.

Pure arithmetic over numbers the rest of the system supplies.  Nothing here
reads a clock, a config file or a database; the layering test holds this
package to `domain` imports only, because §7.2's argument is a derivation and
a derivation that needs a settings object is one nobody can check.

* `policy` — the sqrt-rule, the budget solve, the objective, the ordering.
* `quota`  — the token bucket that makes an allocated budget an enforced one.
"""

from liveness.scheduler.policy import (
    BudgetInfeasible,
    backoff_ttl_s,
    exact_stale_fraction,
    expected_stale_fraction,
    interval_after_probe,
    next_check_at,
    priority,
    schedule_ttls,
    solve_k,
    spend_rps,
    ttl_seconds,
)
from liveness.scheduler.quota import TokenBucket

__all__ = [
    "BudgetInfeasible",
    "TokenBucket",
    "backoff_ttl_s",
    "exact_stale_fraction",
    "expected_stale_fraction",
    "interval_after_probe",
    "next_check_at",
    "priority",
    "schedule_ttls",
    "solve_k",
    "spend_rps",
    "ttl_seconds",
]
