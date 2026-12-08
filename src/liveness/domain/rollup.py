"""One job, several listings, one answer.

This is the smallest piece of logic in the system and the one most worth
getting right: it is what decides whether a job disappears from 100,000 decks.

**Authority-weighted, not majority.**  Counting votes would be the obvious
implementation and it is wrong here, because the sources are not peers.  An
employer's own applicant tracking system dropping a requisition is the
employer saying the role is filled.  Three aggregators still listing it means
three aggregators have not noticed yet — which is the normal state of affairs,
not evidence against.

So one Tier-A `CLOSED` outranks any number of Tier-C `OPEN`.  That is rule 1,
and it is the force multiplier in the whole design: a single feed read closes
every copy of a job at once, including copies on sources we cannot probe and
copies we have never seen.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from liveness.domain.enums import Liveness, RollupRule
from liveness.domain.models import JobVerdict, ListingObservation

#: User reports needed before they alone close a job.
#:
#: One report is not enough: a user who could not apply may have hit a login
#: wall, a regional block, or their own network.  Two independent reports of the
#: same thing is a different claim.  A default argument rather than a constant
#: read from configuration, because this module may not import configuration —
#: the composition root passes a different value if the signal is ever
#: calibrated against `probe_log`.
DEFAULT_REPORT_THRESHOLD = 2


def roll_up(
    observations: Sequence[ListingObservation],
    *,
    now: datetime,
    user_reports: int = 0,
    report_threshold: int = DEFAULT_REPORT_THRESHOLD,
) -> JobVerdict:
    """Collapse every listing of a job into the verdict the gate reads.

    Pure, total, and ordered exactly as the table in architecture.md §4.3.  The
    order is the specification: each rule is tried in turn and the first one
    that matches wins, so adding a rule later means deciding where it sits
    rather than how it combines.
    """
    if not observations:
        # No listings at all is not an open job and not a closed one.  A job
        # with nothing to observe is exactly what UNCERTAIN is for, and
        # returning OPEN here would make "we have no idea" indistinguishable
        # from "we checked".
        return JobVerdict(state=Liveness.UNCERTAIN, rule=RollupRule.NO_EVIDENCE)

    # -- 1 · a source that enumerates open requisitions says this one is gone.
    authoritative_closures = [
        o
        for o in observations
        if o.state is Liveness.CLOSED and o.source_class.proves_closure_by_absence
    ]
    if authoritative_closures:
        decider = min(authoritative_closures, key=lambda o: o.closed_at or now)
        return JobVerdict(
            state=Liveness.CLOSED,
            rule=RollupRule.ATS_AUTHORITY,
            decided_by=decider.stable_job_id,
            closed_at=decider.closed_at or now,
        )

    # -- 2 · enough users independently reported they could not apply.
    if user_reports >= report_threshold:
        return JobVerdict(
            state=Liveness.CLOSED,
            rule=RollupRule.USER_REPORTS,
            closed_at=now,
        )

    # -- 3 · every copy we know of is closed.
    #
    # The job closed when the *last* copy did, not the first: until that moment
    # there was still somewhere a user could have applied.
    if all(o.state is Liveness.CLOSED for o in observations):
        decider = max(observations, key=lambda o: o.closed_at or now)
        return JobVerdict(
            state=Liveness.CLOSED,
            rule=RollupRule.ALL_LISTINGS_CLOSED,
            decided_by=decider.stable_job_id,
            closed_at=decider.closed_at or now,
        )

    # -- 4 · at least one copy was open, recently enough to still mean something.
    #
    # Freshness is per listing, because TTLs are per source (§4.4).  An open
    # verdict from a fortnight ago is not evidence about today, and treating it
    # as such is how a system ends up confidently showing dead jobs.
    fresh_open = [o for o in observations if o.state is Liveness.OPEN and o.is_fresh_at(now)]
    if fresh_open:
        decider = max(fresh_open, key=lambda o: o.last_checked_at or now)
        return JobVerdict(
            state=Liveness.OPEN,
            rule=RollupRule.FRESH_OPEN_LISTING,
            decided_by=decider.stable_job_id,
        )

    # -- 5 · something is open, but nothing recent enough to stand behind.
    #
    # Not CLOSED: no one observed a closure.  Not OPEN: no one observed it
    # open recently either.  This is the state the scheduler prioritises and
    # the state preflight always probes regardless of its freshness budget.
    return JobVerdict(state=Liveness.UNCERTAIN, rule=RollupRule.NO_EVIDENCE)
