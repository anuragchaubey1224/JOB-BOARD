"""Truth first, cache second, and a way back from the gap between them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, RollupRule
from liveness.domain.models import Verdict
from liveness.store.memory import InMemoryLivenessCache, UnavailableCache
from liveness.store.writer import LivenessWriter

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)

CLOSE = Verdict(state=Liveness.CLOSED, kind=ProbeKind.ATS_FEED, confidence=1.0, observed_at=NOW)
STILL_OPEN = Verdict(state=Liveness.OPEN, kind=ProbeKind.HTTP_OK, confidence=1.0, observed_at=NOW)


async def test_a_closure_reaches_the_cache(store, seeded) -> None:
    cache = InMemoryLivenessCache()
    writer = LivenessWriter(store, cache)

    await writer.apply("greenhouse:1", CLOSE, next_check_at=LATER, now=NOW)

    assert await cache.closed_among(["jobkey0000000001"]) == {"jobkey0000000001"}


async def test_the_cache_is_only_touched_when_the_verdict_moves(store, seeded) -> None:
    """Most probes confirm what was already known. Mirroring those would turn
    a read-mostly cache into a write-heavy one for no change in what any user
    sees."""
    published: list[str] = []

    class Counting(InMemoryLivenessCache):
        async def publish(self, job_key, verdict):  # type: ignore[override]
            published.append(job_key)
            await super().publish(job_key, verdict)

    writer = LivenessWriter(store, Counting())
    await writer.apply("linkedin:2", STILL_OPEN, next_check_at=LATER, now=NOW)
    await writer.apply("linkedin:2", STILL_OPEN, next_check_at=LATER, now=NOW)
    await writer.apply("linkedin:2", STILL_OPEN, next_check_at=LATER, now=NOW)

    assert published == ["jobkey0000000001"]


async def test_a_cache_failure_does_not_fail_the_write(store, seeded) -> None:
    """Truth is already committed. Failing the caller here would make a probe
    worker retry a probe whose result is safely stored, and spend quota
    re-learning something known."""
    writer = LivenessWriter(store, UnavailableCache())

    applied = await writer.apply("greenhouse:1", CLOSE, next_check_at=LATER, now=NOW)

    assert applied.after.state is Liveness.CLOSED
    assert (await store.job_verdict("jobkey0000000001")).state is Liveness.CLOSED


async def test_reconciliation_repairs_the_gap(store, seeded) -> None:
    """The one-directional window: commit succeeded, publish did not, so the
    gate is showing a job truth knows is closed. Replaying verdicts changed
    since a watermark closes it."""
    broken = LivenessWriter(store, UnavailableCache())
    await broken.apply("greenhouse:1", CLOSE, next_check_at=LATER, now=NOW)

    cache = InMemoryLivenessCache()
    assert await cache.closed_among(["jobkey0000000001"]) == set()

    repaired = LivenessWriter(store, cache)
    watermark = await repaired.reconcile(NOW - timedelta(days=1))

    assert await cache.closed_among(["jobkey0000000001"]) == {"jobkey0000000001"}
    assert watermark > NOW - timedelta(days=1)


async def test_reconciling_twice_is_harmless(store, seeded) -> None:
    """At-least-once delivery, so replaying more than necessary has to cost
    nothing. `publish` is idempotent in both directions."""
    cache = InMemoryLivenessCache()
    writer = LivenessWriter(store, cache)
    await writer.apply("greenhouse:1", CLOSE, next_check_at=LATER, now=NOW)

    watermark = await writer.reconcile(NOW - timedelta(days=1))
    again = await writer.reconcile(watermark)

    assert again == watermark
    assert await cache.closed_among(["jobkey0000000001"]) == {"jobkey0000000001"}


async def test_rebuilding_from_truth_replaces_a_wrong_set(store, seeded) -> None:
    cache = InMemoryLivenessCache()
    writer = LivenessWriter(store, cache)
    await cache.rebuild_closed(["a-job-that-is-not-closed"])

    await writer.apply("greenhouse:1", CLOSE, next_check_at=LATER, now=NOW)
    count = await writer.rebuild_cache()

    assert count == 1
    assert await cache.closed_among(["a-job-that-is-not-closed", "jobkey0000000001"]) == {
        "jobkey0000000001"
    }


async def test_a_user_report_is_counted_once_per_person(store, seeded) -> None:
    """One person retrying a broken link three times is one report, not three.

    The guard that makes the report rule safe to act on: §4.3 rule 2 closes a
    job on two reports, so if a single frustrated user could supply both, the
    cheapest evidence in the system would also be the easiest to forge.
    """
    writer = LivenessWriter(store, InMemoryLivenessCache())
    assert (await writer.report_unapplyable("jobkey0000000001", "user-a"))[0] == 1
    assert (await writer.report_unapplyable("jobkey0000000001", "user-a"))[0] == 1
    assert (await writer.report_unapplyable("jobkey0000000001", "user-b"))[0] == 2


async def test_a_single_report_changes_nothing_yet(store, seeded) -> None:
    """Below the threshold nothing is re-rolled, because nothing can have
    changed — no other §4.3 rule reads this count."""
    writer = LivenessWriter(store, InMemoryLivenessCache())
    count, applied = await writer.report_unapplyable("jobkey0000000001", "user-a")
    assert (count, applied) == (1, None)


async def test_the_second_report_closes_the_job_without_a_probe(store, seeded) -> None:
    """The gap Part 8 found. §4.3 rule 2 reads the report count, but the
    rollup only ran when something was *probed* — so a job with enough reports
    stayed visible until its next scheduled check. On a cold listing that is
    half a day, and a reported job is by definition one users are clicking
    right now.
    """
    cache = InMemoryLivenessCache()
    writer = LivenessWriter(store, cache)
    await writer.report_unapplyable("jobkey0000000001", "user-a")
    count, applied = await writer.report_unapplyable("jobkey0000000001", "user-b")

    assert count == 2
    assert applied is not None
    assert applied.changed is True
    assert applied.after.state is Liveness.CLOSED
    assert applied.after.rule is RollupRule.USER_REPORTS
    # and the gate sees it immediately, with no probe anywhere in this test
    assert await cache.closed_among(["jobkey0000000001"]) == {"jobkey0000000001"}
