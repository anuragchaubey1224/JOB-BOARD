"""Part 7 — the probe that runs because somebody meant it.

The sweeper spends a budget guessing which jobs matter. Preflight is told: a
user pressed Apply, or a tailoring session is about to start on this job. That
is the strongest demand signal the system has, and it arrives at the moment a
wrong answer is most expensive.

Three pieces, and only the first is a decision:

* `freshness` — §5.6's rule, a condition rather than a component;
* `singleflight` — insurance against a tail, explicitly not a saving;
* `service` — the orchestration, which also writes back so that clicks
  subsidise the sweep.
"""

from liveness.preflight.freshness import (
    DEFAULT_BUDGET,
    Budget,
    Reason,
    Ruling,
    should_probe,
)
from liveness.preflight.service import (
    PreflightCounters,
    PreflightResult,
    PreflightService,
    UnknownListing,
)
from liveness.preflight.singleflight import SingleFlight

__all__ = [
    "DEFAULT_BUDGET",
    "Budget",
    "PreflightCounters",
    "PreflightResult",
    "PreflightService",
    "Reason",
    "Ruling",
    "SingleFlight",
    "UnknownListing",
    "should_probe",
]
