"""The loop: claim, spend, probe, write, reschedule.

This is where everything built so far meets, and it is deliberately the
thinnest part of the system.  Nothing is decided here.  Whether a response
means closed was decided in Part 4, when to look again in Part 5, what a
verdict does to a job in Parts 1 and 2 — the sweeper's job is to make those
happen in the right order without spending quota it does not have.

**The invariant with teeth.**  A probe that fails must produce UNCERTAIN, never
CLOSED.  The asymmetric error costs the whole design rests on (§2) are only
real if that holds on every path through this file, including the ones that run
when a source is having a bad day — which is precisely when the most listings
go through them at once.  It is enforced in three independent places:
`Verdict` refuses the construction, `unreachable_board` shares no code with the
success path, and `test_no_failure_can_close_a_job` drives every failure mode
through the sweeper and reads what was written.

**Two clocks, on purpose.**  `now` is wall time and lands in verdicts and in
`next_check_at`; `clock` is monotonic seconds and only ever feeds the token
bucket.  Using wall time for rate limiting would let an NTP step hand out free
quota, and using monotonic time for a timestamp would write a meaningless
number into the audit log.
"""

from __future__ import annotations

import json
import logging
import random
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from liveness.domain.enums import Liveness, ProbeKind
from liveness.domain.models import Listing, Verdict
from liveness.probes.ats import (
    FEEDS,
    BoardFeed,
    snapshot_from_payload,
    sweep_board,
    unreachable_board,
)
from liveness.probes.http import Fetcher, FetchFailed
from liveness.probes.probe import HttpProbe
from liveness.scheduler.policy import backoff_ttl_s, ttl_seconds
from liveness.store.ports import Claim, LivenessStore
from liveness.store.writer import LivenessWriter
from liveness.sweeper.plan import SourcePlan, plan_source

logger = logging.getLogger(__name__)

#: How long a claimed batch stays claimed.  Long enough that a slow source
#: does not have its work re-claimed underneath it, short enough that a worker
#: killed mid-batch returns its listings within a few minutes.
DEFAULT_LEASE_S = 300
DEFAULT_BATCH = 200


@dataclass(slots=True)
class SweepResult:
    """What one batch did.  Counters, because every one of them is a metric
    §10 asks for and none of them should need a log parser to recover."""

    source: str
    claimed: int = 0
    probed: int = 0
    feed_reads: int = 0
    verdicts: int = 0
    changed: int = 0
    failures: int = 0
    deferred: int = 0
    rate_limited: bool = False
    closed: list[str] = field(default_factory=list)

    @property
    def requests(self) -> int:
        """Actual network calls — the number the quota is denominated in.

        Not `probed`: a Tier-A board read settles every listing on that board,
        which is why 8.5% of listings cost almost nothing to keep fresh.
        """
        return self.probed + self.feed_reads


class Sweeper:
    """One sweeper serves every source; a source's differences are its plan."""

    def __init__(
        self,
        store: LivenessStore,
        writer: LivenessWriter,
        fetcher: Fetcher,
        *,
        feeds: dict[str, BoardFeed] | None = None,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._store = store
        self._writer = writer
        self._fetcher = fetcher
        self._probe = HttpProbe(fetcher)
        self._feeds = FEEDS if feeds is None else feeds
        self._clock = clock
        self._jitter = jitter

    # ------------------------------------------------------------------ #

    async def run_cycle(
        self,
        *,
        limit: int = DEFAULT_BATCH,
        lease_s: int = DEFAULT_LEASE_S,
        now: datetime | None = None,
    ) -> list[SweepResult]:
        """Plan every source, then sweep one batch of each (§5.3).

        One batch per source per cycle rather than draining a source to
        exhaustion, so a source with a large backlog cannot starve the others
        — and so the token bucket has wall-clock time to refill between a
        source's batches instead of being emptied in a tight loop.

        Planning is inside the cycle because that is its cadence: a policy
        edited between cycles takes effect at the next one, which is what
        makes `source_policy` an operational control rather than a config
        file.
        """
        moment = now or datetime.now(UTC)
        results: list[SweepResult] = []
        for policy in await self._store.source_policies():
            if not policy.enabled:
                continue
            plan = await plan_source(self._store, policy)
            results.append(await self.sweep(plan, limit=limit, lease_s=lease_s, now=moment))
        return results

    async def sweep(
        self,
        plan: SourcePlan,
        *,
        limit: int = DEFAULT_BATCH,
        lease_s: int = DEFAULT_LEASE_S,
        now: datetime | None = None,
    ) -> SweepResult:
        """One batch against one source."""
        moment = now or datetime.now(UTC)
        result = SweepResult(source=plan.source)

        if not plan.policy.enabled:
            # Disabling a source is a row update (§4.4). Returning before the
            # claim matters: claiming would push `next_check_at` out by a
            # lease for work that is not going to happen.
            logger.info("%s is disabled; nothing claimed", plan.source)
            return result

        claims = await self._store.claim_due(plan.source, limit=limit, lease_s=lease_s, now=moment)
        result.claimed = len(claims)
        if not claims:
            return result

        batched, individual = _partition(claims, self._feeds)
        verdicts: list[tuple[Claim, Verdict]] = []

        verdicts += await self._sweep_boards(batched, plan, result, moment)
        verdicts += await self._probe_each(individual, plan, result, moment)

        for claim, verdict in verdicts:
            await self._write(claim, verdict, plan, result, moment)
        return result

    # ------------------------------------------------------------------ #
    #  tier A — one request settles a whole board
    # ------------------------------------------------------------------ #

    async def _sweep_boards(
        self,
        claims: Sequence[Claim],
        plan: SourcePlan,
        result: SweepResult,
        now: datetime,
    ) -> list[tuple[Claim, Verdict]]:
        if not claims:
            return []

        by_board: dict[str, list[Claim]] = defaultdict(list)
        for claim in claims:
            by_board[claim.listing.ats_board or ""].append(claim)

        feed = self._feeds[plan.source]
        out: list[tuple[Claim, Verdict]] = []

        groups = list(by_board.items())
        for index, (board, group) in enumerate(groups):
            if not plan.bucket.take(self._clock()):
                # Out of quota is a fact about the source, not about this
                # board, so the rest of the tier stops too. The lease has
                # already pushed every one of them out; they come back.
                result.deferred += sum(len(rest) for _b, rest in groups[index:])
                break
            result.feed_reads += 1
            listings = [claim.listing for claim in group]
            try:
                response = await self._fetcher.get(feed.url(board))
                if response.status != 200:
                    raise FetchFailed(f"HTTP {response.status} from {feed.source} board feed")
                snapshot = snapshot_from_payload(
                    feed, board, json.loads(response.text), fetched_at=now
                )
            except (FetchFailed, ValueError) as exc:
                # ValueError covers a feed that answered 200 with something
                # that is not the JSON we expect. An unreadable board is an
                # unknown board, which is not an empty board.
                result.failures += len(group)
                out += _pair(group, unreachable_board(listings, str(exc), now=now))
                continue
            out += _pair(group, sweep_board(listings, snapshot, now=now))

        return out

    # ------------------------------------------------------------------ #
    #  tier B — one request per listing
    # ------------------------------------------------------------------ #

    async def _probe_each(
        self,
        claims: Sequence[Claim],
        plan: SourcePlan,
        result: SweepResult,
        now: datetime,
    ) -> list[tuple[Claim, Verdict]]:
        out: list[tuple[Claim, Verdict]] = []
        for index, claim in enumerate(claims):
            if result.rate_limited:
                # The source has told us to stop. Finishing the batch would be
                # spending quota to collect more 429s, and §8 says a blocked
                # source is never evidence about a job.
                result.deferred += len(claims) - index
                break
            if not plan.bucket.take(self._clock()):
                result.deferred += len(claims) - index
                break
            result.probed += 1
            verdict = await self._probe.check(claim.listing, now=now)
            if verdict.kind is ProbeKind.RATE_LIMITED:
                result.rate_limited = True
                logger.warning("%s rate-limited us; standing down for this batch", plan.source)
            if verdict.is_failure:
                result.failures += 1
            out.append((claim, verdict))
        return out

    # ------------------------------------------------------------------ #

    async def _write(
        self,
        claim: Claim,
        verdict: Verdict,
        plan: SourcePlan,
        result: SweepResult,
        now: datetime,
    ) -> None:
        next_at = now + timedelta(seconds=self._interval(claim, verdict, plan))
        applied = await self._writer.apply(
            claim.stable_job_id, verdict, next_check_at=next_at, now=now
        )
        result.verdicts += 1
        if applied.changed:
            result.changed += 1
            if applied.after.state is Liveness.CLOSED:
                result.closed.append(applied.job_key)

    def _interval(self, claim: Claim, verdict: Verdict, plan: SourcePlan) -> float:
        """When to look again — the one decision the sweeper delegates twice.

        A failure leaves the popularity rule and goes onto a doubling
        interval; anything else goes back onto the sqrt-rule at this source's
        own `k`. Nothing is computed here; both branches call Part 5.
        """
        policy = plan.policy
        if verdict.is_failure:
            return backoff_ttl_s(
                claim.consecutive_fail + 1,
                base_ttl_s=policy.min_ttl_s,
                max_ttl_s=policy.max_ttl_s,
                jitter=self._jitter(),
            )
        return ttl_seconds(
            claim.impressions,
            k=plan.k,
            min_ttl_s=policy.min_ttl_s,
            max_ttl_s=policy.max_ttl_s,
        )


# --------------------------------------------------------------------------- #


def _partition(
    claims: Sequence[Claim], feeds: dict[str, BoardFeed]
) -> tuple[list[Claim], list[Claim]]:
    """Split a batch into "settled by a board read" and "needs its own request".

    Driven by `source_class` and the presence of a board token, not by the
    source's name — a source that gains an ATS board becomes batchable by an
    UPDATE to `source_policy` and a backfill of `ats_board`, with no deploy.
    """
    batched: list[Claim] = []
    individual: list[Claim] = []
    for claim in claims:
        listing = claim.listing
        if (
            listing.source_class.proves_closure_by_absence
            and listing.ats_board
            and listing.source in feeds
        ):
            batched.append(claim)
        else:
            individual.append(claim)
    return batched, individual


def _pair(
    claims: Sequence[Claim], results: Sequence[tuple[Listing, Verdict]]
) -> list[tuple[Claim, Verdict]]:
    """Re-attach verdicts to the claims they came from.

    The probe layer only ever sees `Listing`, so it hands back listings. The
    sweeper needs the claim again to reschedule, and matching on
    `stable_job_id` keeps that honest if the probe layer ever reorders.
    """
    by_id = {claim.stable_job_id: claim for claim in claims}
    return [(by_id[listing.stable_job_id], verdict) for listing, verdict in results]
