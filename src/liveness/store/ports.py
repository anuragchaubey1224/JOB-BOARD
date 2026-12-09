"""What the rest of the system is allowed to ask of storage.

Two protocols, deliberately narrow, because they describe two things with
different guarantees:

* **`LivenessStore` is truth.**  Postgres.  Everything that must survive a
  restart and everything that must be transactional lives behind it.
* **`LivenessCache` is a derived copy.**  Redis.  It exists so the read path
  costs one round trip instead of a query, and the system is correct without
  it — slower, but correct (architecture.md §5.1, principle P6).

They are protocols rather than classes for a reason that pays off immediately:
Part 3's gate has to be testable without Docker, and "what happens when the
cache is down" has to be a test rather than a paragraph.  `memory.py`
implements both, and `tests/store/test_contract.py` runs the same suite against
the in-memory and the Postgres implementation, so the protocol cannot quietly
become Postgres-shaped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from liveness.domain.enums import Liveness
from liveness.domain.models import (
    DeckItem,
    Job,
    JobVerdict,
    Listing,
    SourcePolicy,
    Verdict,
)


class CacheNotReady(RuntimeError):
    """The cache is reachable but has not been populated from truth.

    The distinction this exists for is the one the whole system is built on,
    turned inward: an empty closed set and an unknown closed set look
    identical, and only one of them means "no jobs are closed".  A cache that
    answers "nothing is closed" after a restart is not unavailable — it is
    confidently wrong, which is worse, because no fallback triggers.

    Three states, never two (principle P3), applied to the cache itself.
    """


@dataclass(frozen=True, slots=True)
class VerdictApplied:
    """What one `apply_verdict` call did.

    `changed` is the only thing the caller usually acts on: it is the answer to
    "does the cache need telling", and therefore to "did this write just remove
    a job from every deck".
    """

    job_key: str
    before: Liveness
    after: JobVerdict
    changed: bool


@dataclass(frozen=True, slots=True)
class StoreMetrics:
    """What §10 asks for and the database can actually answer.

    `false_close_rate` is absent, and its absence is the honest part: measuring
    it needs ground truth about jobs we declared closed, which is exactly what
    nobody has.  §10 names it as the guardrail metric; what stands in for it
    until there is a sampling process is the rollup's refusal to close on weak
    evidence, which is a property of the code rather than a number on a
    dashboard.
    """

    jobs_total: int
    jobs_by_state: dict[str, int]
    listings_total: int
    verdict_coverage: float
    overdue_listings: int
    sweeper_lag_s_p95: float
    probes_24h_by_source: dict[str, int]
    expected_stale_impression_rate: float
    #: Probes used in the last day as a share of `source_policy.daily_limit`.
    #: §10's cost row.  Above 1.0 means the source is being over-probed and
    #: the quota is not holding; near 0 means budget is going unspent while
    #: `sweeper_lag` may be rising, which is a different fault with the same
    #: symptom.
    quota_utilisation: dict[str, float]
    #: Which §4.3 rule settled each job's verdict.  P7 says a close must be
    #: traceable to an observation; this is that traceability in aggregate,
    #: and it is the first place a misbehaving rule shows up.
    verdicts_by_rule: dict[str, int]
    #: Seconds between the last probe that saw a listing open and the first
    #: that saw it closed — the window a closed job stayed visible in.  The
    #: empirical companion to `expected_stale_impression_rate`, which is
    #: modelled from the schedule rather than observed.
    closure_detection_lag_s_p50: float
    closure_detection_lag_s_p95: float


@dataclass(frozen=True, slots=True)
class Claim:
    """A listing taken off the queue, with the scheduling state to put it back.

    `Listing` deliberately carries only what a probe needs, so that a probe
    adapter cannot reach for `impressions` or `next_check_at` — that
    separation is what keeps the probe layer pure, and a test in Part 2
    asserts those fields are absent from it.  But the sweeper *does* need
    them: the sqrt-rule's only input is popularity, and backoff's only input
    is the failure count.

    So they travel beside the listing rather than inside it.  A probe is
    handed `claim.listing` and can learn nothing else.
    """

    listing: Listing
    impressions: int
    consecutive_fail: int
    state: Liveness = Liveness.UNCERTAIN
    last_checked_at: datetime | None = None

    @property
    def stable_job_id(self) -> str:
        return self.listing.stable_job_id

    def age_s(self, now: datetime) -> float | None:
        """Seconds since this listing was last checked, or `None` if never.

        `None` and "a very large number" are different answers and preflight
        treats them differently, so they are different values here too.
        """
        if self.last_checked_at is None:
            return None
        return (now - self.last_checked_at).total_seconds()


@dataclass(frozen=True, slots=True)
class Freshness:
    """The label attached to an `UNCERTAIN` job on the read path (§5.1)."""

    state: Liveness
    checked_at: datetime | None


class LivenessStore(Protocol):
    """Truth.  One writer, one transaction per verdict."""

    async def upsert_job(self, job: Job) -> None: ...

    async def hazard_exposure(self) -> dict[str, tuple[int, float]]:
        """Per source, `(closures observed, listing-days observed)`.

        The two numbers an exponential hazard fit needs, and nothing else.
        Returning counts rather than a rate keeps the arithmetic in
        `metrics.hazard`, where it can be checked by hand without a database.
        """
        ...

    async def company_keys(self) -> list[str]:
        """Every canonical company key already stored.

        Ingest seeds its identity resolver from this, so a job arriving today
        under a different spelling of its employer collapses onto the job that
        arrived last week rather than becoming a second job that closes
        separately.  Returned whole rather than queried per record: the set is
        small (one row per employer, not per job) and one round trip beats one
        per listing.
        """
        ...

    async def upsert_listing(
        self, listing: Listing, *, next_check_at: datetime, posted_at: datetime | None = None
    ) -> None: ...

    async def apply_verdict(
        self,
        stable_job_id: str,
        verdict: Verdict,
        *,
        next_check_at: datetime,
        now: datetime | None = None,
    ) -> VerdictApplied:
        """Record one probe result and re-decide the job.  **One transaction.**

        Listing row, rollup, `job_liveness`, `probe_log` — together or not at
        all.  R2 is this single write: whether a job is hidden from one deck or
        from a hundred thousand costs the same, because no per-user state
        exists to fan out to.
        """
        ...

    async def claim_due(
        self, source: str, *, limit: int, lease_s: int, now: datetime | None = None
    ) -> list[Claim]:
        """Take a batch of due listings for exclusive work.

        `FOR UPDATE SKIP LOCKED` plus a lease: the lock holds for the statement,
        the lease holds until the work is done or the lease expires, so a worker
        that dies does not strand its batch.
        """
        ...

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        """Which of these jobs are closed.  The gate's fallback when Redis is
        unavailable — slower than the cache, and the same answer."""
        ...

    async def job_verdict(self, job_key: str) -> JobVerdict | None: ...

    async def bump_impressions(self, counts: Mapping[str, int]) -> None:
        """Add deck-assembly counts to the scheduler's popularity signal.

        Counted at assembly, never at render: the number of decks containing a
        job is known when the decks are built, so the obvious design — a row or
        an INCR per impression — would be a million writes a cycle for a number
        already in hand (§7.3).
        """
        ...

    async def deck(self, deck_id: str) -> list[DeckItem]:
        """A stored deck, in rank order.

        §4.6 is blunt that deck tables are shown for the seam, not owned by
        this system: on a real platform the deck read is already written and
        only the gate is ours.  This exists so the demo has something to gate
        and so the seam is a method rather than a paragraph.
        """
        ...

    async def reroll(self, job_key: str, *, now: datetime | None = None) -> VerdictApplied:
        """Re-decide a job from the observations already stored.  No probe.

        For the one rule in §4.3 whose input does not arrive through a probe:
        user reports.  Without this a job with enough reports would stay
        visible until its next scheduled check, which on a cold listing is
        half a day — and a reported job is by definition one users are
        clicking right now.
        """
        ...

    async def metrics(self, *, now: datetime | None = None) -> StoreMetrics:
        """§10's measurable rows, in one round trip."""
        ...

    async def record_user_report(self, job_key: str, user_id: str) -> int:
        """Record that a user could not apply; return the distinct report count.

        Distinct by construction: one person retrying a broken link three times
        is one report, not three.
        """
        ...

    async def verdicts_changed_since(
        self, watermark: datetime, *, limit: int = 1000
    ) -> list[tuple[str, Liveness, datetime]]:
        """Verdicts that changed since a watermark, for cache reconciliation."""
        ...

    async def closed_job_keys(self) -> list[str]:
        """Every closed job, for rebuilding the cache from truth."""
        ...

    async def claim(self, stable_job_id: str) -> Claim | None:
        """One listing by id, for preflight.  **Not leased.**

        `claim_due` leases because a batch is worked over minutes and two
        workers must not take the same row.  Preflight is one synchronous
        probe on a user's click: leasing would hide the listing from the
        sweeper for five minutes to protect a half-second of work, and the
        write at the end pushes `next_check_at` forward anyway.

        A preflight and a sweep can therefore race on the same listing.  They
        are two honest observations seconds apart, `apply_verdict` serialises
        them on the job row, and the later one wins — which is the one that
        should.
        """
        ...

    async def source_policies(self) -> list[SourcePolicy]:
        """Every source's behaviour, as data (§4.4).

        Read by the sweeper at the top of a cycle rather than baked in, which
        is the point of the table: disabling a source that has started
        blocking us is an UPDATE, and it takes effect on the next cycle.
        """
        ...

    async def impressions_for(self, source: str, *, limit: int = 100_000) -> list[float]:
        """Impression counts for one source's live listings, descending.

        The input to `solve_k`, and a separate call because it is a different
        cadence: the allocation constant is recomputed once a cycle, after
        deck assembly has updated popularity, not once a batch.  Per batch it
        would be a table scan per batch, which is the cost §7.3 exists to
        avoid.
        """
        ...


class LivenessCache(Protocol):
    """A derived copy of the one question the read path asks."""

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        """One round trip for a whole deck.  The hot path and nothing else.

        Raises `CacheNotReady` if the cache has not been built from truth, so
        the caller falls through instead of trusting an empty answer.
        """
        ...

    async def publish(self, job_key: str, verdict: JobVerdict) -> None:
        """Mirror one verdict.  Idempotent, because reconciliation replays."""
        ...

    async def freshness(self, job_keys: Sequence[str]) -> dict[str, Freshness]: ...

    async def rebuild_closed(self, job_keys: Sequence[str]) -> None:
        """Replace the closed set wholesale.

        Written into a new key and swapped, never mutated in place: a set being
        rebuilt in place is a set that is briefly missing most of its members,
        and every read during that window shows closed jobs (§4.7).
        """
        ...
