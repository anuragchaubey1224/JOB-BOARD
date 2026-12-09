"""The single writer: truth first, cache second, and a way back from the gap.

`apply_verdict` commits in Postgres and then mirrors into Redis.  Those are two
systems, so there is a window between them, and it is worth being explicit
about which way it fails:

* **commit succeeds, publish fails** — the cache is missing a closure, and the
  gate shows a job that truth knows is closed.  R1 is violated until repaired.
* **publish succeeds, commit fails** — cannot happen in this order.

The window is therefore one-directional and repairable, which is why the order
is this way round and not the other.  Repair is `reconcile`, replaying every
verdict that changed since a watermark.  `publish` is idempotent, so replaying
more than necessary costs nothing.

**Why not a transactional outbox.**  It is the textbook answer and it is
correct: a row written in the same transaction, drained by a worker, gives
at-least-once delivery with no window at all.  It also adds a table, a drain
loop, and a second thing that can fall behind.  What is here instead reuses
`job_liveness.updated_at`, which already exists and is already indexed, and
gets the same at-least-once property with the window bounded by how often
`reconcile` runs.  The outbox is the upgrade if the window ever proves to
matter; this is the version that is worth its weight today.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from liveness.domain.models import Verdict
from liveness.domain.rollup import DEFAULT_REPORT_THRESHOLD
from liveness.store.ports import LivenessCache, LivenessStore, VerdictApplied

logger = logging.getLogger(__name__)


class LivenessWriter:
    """The Liveness Store component of architecture.md §3, both halves of it."""

    def __init__(self, store: LivenessStore, cache: LivenessCache) -> None:
        self._store = store
        self._cache = cache

    async def apply(
        self,
        stable_job_id: str,
        verdict: Verdict,
        *,
        next_check_at: datetime,
        now: datetime | None = None,
    ) -> VerdictApplied:
        """Record a probe result and, if the job's verdict moved, say so.

        The cache is only touched when the rollup changed.  Most probes confirm
        what was already known — an open job found open — and publishing those
        would turn a read-mostly cache into a write-heavy one for no change in
        what any user sees.
        """
        applied = await self._store.apply_verdict(
            stable_job_id, verdict, next_check_at=next_check_at, now=now
        )
        if applied.changed:
            await self._mirror(applied)
        return applied

    async def report_unapplyable(
        self, job_key: str, user_id: str, *, threshold: int = DEFAULT_REPORT_THRESHOLD
    ) -> tuple[int, VerdictApplied | None]:
        """A user could not apply.  The strongest evidence available and the
        cheapest to collect — the only signal that comes from someone who
        actually tried.

        Recording it is not enough.  §4.3 rule 2 reads the report count, but
        the rollup only runs when something is *probed*, so a job with enough
        reports would stay visible until its next scheduled check — which on a
        cold listing is half a day, and a reported job is by definition one
        that users are clicking right now.  So crossing the threshold
        re-decides the job immediately, with no network call.

        Below the threshold nothing is re-rolled, because nothing can have
        changed: no other §4.3 rule reads this count.
        """
        reports = await self._store.record_user_report(job_key, user_id)
        if reports < threshold:
            return reports, None

        applied = await self._store.reroll(job_key)
        if applied.changed:
            await self._mirror(applied)
        return reports, applied

    async def _mirror(self, applied: VerdictApplied) -> None:
        try:
            await self._cache.publish(applied.job_key, applied.after)
        except Exception:
            # Never propagated.  Truth is already committed; failing the caller
            # here would make a probe worker retry a probe whose result is
            # safely stored, and spend quota re-learning something known.
            logger.exception(
                "cache publish failed for %s (state=%s); reconcile will repair",
                applied.job_key,
                applied.after.state.name,
            )

    async def reconcile(self, since: datetime, *, limit: int = 1000) -> datetime:
        """Replay verdict changes into the cache.  Returns the new watermark.

        The watermark is the caller's to hold.  Keeping it here would make this
        object stateful and make two instances of it quietly disagree; keeping
        it with the loop that runs reconciliation makes restart behaviour
        visible — on restart the watermark is older, so more is replayed, which
        is the safe direction.
        """
        changes = await self._store.verdicts_changed_since(since, limit=limit)
        if not changes:
            return since

        watermark = since
        for job_key, _state, updated_at in changes:
            verdict = await self._store.job_verdict(job_key)
            if verdict is not None:
                await self._cache.publish(job_key, verdict)
            watermark = max(watermark, updated_at)

        logger.info("reconciled %d verdicts up to %s", len(changes), watermark.isoformat())
        return watermark

    async def rebuild_cache(self) -> int:
        """Rebuild the closed set from truth.  Returns how many members it has.

        For a cold Redis, or after a reconciliation gap long enough that
        replaying changes is slower than starting again.
        """
        closed = await self._store.closed_job_keys()
        await self._cache.rebuild_closed(closed)
        return len(closed)


def utcnow() -> datetime:
    """One place that reads the clock, so tests can read a different one."""
    return datetime.now(UTC)
