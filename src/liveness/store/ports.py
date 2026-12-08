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
from liveness.domain.models import Job, JobVerdict, Listing, Verdict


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
class Freshness:
    """The label attached to an `UNCERTAIN` job on the read path (§5.1)."""

    state: Liveness
    checked_at: datetime | None


class LivenessStore(Protocol):
    """Truth.  One writer, one transaction per verdict."""

    async def upsert_job(self, job: Job) -> None: ...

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
    ) -> list[Listing]:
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
