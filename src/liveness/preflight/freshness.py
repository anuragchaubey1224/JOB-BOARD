"""Whether to probe on a click — a condition, not a component.

§5.6 measured this and the measurement is the argument, so it is worth having
the numbers next to the code that acts on them.

A dedicated preflight cache is **not** worth building.  With a TTL cache on
OPEN verdicts the saving at a one-minute TTL is 1.2x, because clicks are
spread across too many jobs: even the hottest job draws ~4,770 clicks/day,
which is 0.055/second.

The useful cache already exists — `listing_liveness.last_checked_at`.  The
question is not whether to add storage but whether preflight should trust a
recent stored check:

    F = 0        50,000 probes/day   1.00x   —
    F = 5 min    42,482              1.18x   0.0035% added staleness
    F = 15 min   27,446              1.82x   0.0104%
    F = 30 min   21,036              2.38x   0.0208%

Against a sweeper residual of 0.095%, a 15-minute budget adds about a ninth of
the error already present.

**Why it works is an unplanned consequence of §7.2.**  The sqrt-rule gives
popular jobs short recheck intervals, and popular jobs are the ones that get
clicked — so preflight skips exactly the jobs that generate most of its load,
without anything having been added to make that happen.

**And the primary benefit is latency, not cost.**  When the store says
"checked 30s ago, open", the Apply link opens immediately instead of waiting
half a second, and that happens on the common case.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from liveness.domain.enums import Liveness, SourceClass

#: `F` per source class, in seconds.  `None` means never probe at preflight.
#: Tier A needs no probe: the feed sweep maintains an authoritative local
#: mirror, so a direct fetch would be a worse answer bought with a request.
#: Tier C — the rate-limited majority — gets the longest budget, because the
#: quota `F` protects is the scarcest.
Budget = dict[SourceClass, int | None]

DEFAULT_BUDGET: Budget = dict(
    MappingProxyType(
        {
            SourceClass.AUTHORITATIVE: None,
            SourceClass.SCRAPEABLE: 300,
            SourceClass.HARD: 900,
            SourceClass.UNKNOWN: 900,
        }
    )
)


class Reason(StrEnum):
    """Why preflight did or did not spend a request.  Every one of these is a
    metric line in §10, which is why it is an enum rather than a log string."""

    CLOSED = "closed"
    FEED_MIRROR = "feed-mirror"
    FRESH = "fresh"
    STALE = "stale"
    NEVER_CHECKED = "never-checked"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True, slots=True)
class Ruling:
    probe: bool
    reason: Reason


_TRUST_CLOSED = Ruling(probe=False, reason=Reason.CLOSED)
_TRUST_MIRROR = Ruling(probe=False, reason=Reason.FEED_MIRROR)
_TRUST_FRESH = Ruling(probe=False, reason=Reason.FRESH)
_PROBE_UNCERTAIN = Ruling(probe=True, reason=Reason.UNCERTAIN)
_PROBE_NEVER = Ruling(probe=True, reason=Reason.NEVER_CHECKED)
_PROBE_STALE = Ruling(probe=True, reason=Reason.STALE)


def should_probe(
    *,
    state: Liveness,
    source_class: SourceClass,
    last_checked_at: datetime | None,
    now: datetime,
    budget: Budget | None = None,
) -> Ruling:
    """The §5.6 rule, in the order the rules are tried.

    The order is the specification, and two positions in it are decisions
    rather than consequences:

    1. **CLOSED first.**  Terminal — the answer cannot improve, so a probe
       could only spend a request to confirm it.  In practice this case barely
       arrives: the gate removed the job from the deck before anyone could
       click it.  It is here because "barely" is not "never", and a stale deck
       held open in a browser tab is exactly the path that reaches it.

    2. **UNCERTAIN second — ahead of the Tier-A exemption.**  §5.6 says Tier A
       is never probed, and separately that UNCERTAIN is always probed.  They
       collide on a Tier-A listing whose feed read failed, and UNCERTAIN wins.
       The reasoning: the exemption exists because the feed is a *better*
       answer than a direct fetch, and a failed feed read is not an answer at
       all.  Meanwhile the user is about to spend a tailoring session on this
       job, so this is the highest-value probe the system will ever get the
       chance to make.
    """
    if state is Liveness.CLOSED:
        return _TRUST_CLOSED
    if state is Liveness.UNCERTAIN:
        return _PROBE_UNCERTAIN

    freshness = (budget if budget is not None else DEFAULT_BUDGET).get(
        source_class, DEFAULT_BUDGET[SourceClass.UNKNOWN]
    )
    if freshness is None:
        return _TRUST_MIRROR
    if last_checked_at is None:
        # A guard, not a live path. Ingestion writes UNCERTAIN/UNCHECKED on
        # purpose — "a source handing us the same listing again is not a
        # statement that the job is open" — so rule 2 catches a never-checked
        # listing before this line is reached. What this covers is an OPEN row
        # with a NULL check behind it, which the schema permits and a backfill
        # or a manual UPDATE can produce. Reading the clock against `None` is
        # the alternative, and it is a crash on the Apply path.
        return _PROBE_NEVER
    age_s = (now - last_checked_at).total_seconds()
    return _TRUST_FRESH if age_s <= freshness else _PROBE_STALE
