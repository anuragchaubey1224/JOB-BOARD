"""Claiming work: `FOR UPDATE SKIP LOCKED` as the queue.

architecture.md §12 rejects a broker on the grounds that Postgres already is
one. That is only true if two workers racing for the same head of the queue
never take the same row, so it is proven here rather than asserted.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import Job, Listing, Verdict

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


async def seed_many(store, count: int, *, source: str = "linkedin") -> None:
    await store.upsert_source_policy(
        source,
        source_class=SourceClass.HARD,
        rps_limit=0.2,
        daily_limit=5_000,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=1_209_600,
    )
    for i in range(count):
        key = f"job{i:013d}"
        await store.upsert_job(
            Job(
                job_key=key,
                title_norm="backend engineer",
                company_key=f"acme{i}",
                location_norm="pune",
                first_seen_at=NOW - timedelta(days=1),
            )
        )
        await store.upsert_listing(
            Listing(
                stable_job_id=f"{source}:{i}",
                job_key=key,
                source=source,
                source_class=SourceClass.HARD,
                apply_url=f"https://example.test/{i}",
            ),
            next_check_at=NOW - timedelta(seconds=1),
        )


async def test_two_workers_racing_never_take_the_same_row(store) -> None:
    """The claim that replaces a message broker.

    Eight workers claim ten rows each from a pool of forty due listings. Every
    row must go to exactly one of them. Without SKIP LOCKED the workers would
    block on each other's locks and then hand back duplicates; with it they
    walk past held rows and take the next free one.
    """
    await seed_many(store, 40)

    batches = await asyncio.gather(
        *(store.claim_due("linkedin", limit=10, lease_s=300, now=NOW) for _ in range(8))
    )

    claimed = [listing.stable_job_id for batch in batches for listing in batch]
    assert len(claimed) == len(set(claimed)), "a listing was handed to two workers"
    assert len(claimed) == 40, "every due listing should have been claimed exactly once"


async def test_a_claimed_batch_is_not_immediately_due_again(store) -> None:
    """Without the lease the rows become due the instant the lock is released,
    and every worker fights over the same head of the queue forever."""
    await seed_many(store, 5)

    first = await store.claim_due("linkedin", limit=5, lease_s=300, now=NOW)
    second = await store.claim_due("linkedin", limit=5, lease_s=300, now=NOW)

    assert len(first) == 5
    assert second == []


async def test_a_lease_that_expires_makes_the_work_due_again(store) -> None:
    """A worker that dies mid-batch strands nothing permanently. At-least-once
    probing is the safe direction: probing twice costs a request, skipping
    costs a user a dead application."""
    await seed_many(store, 3)
    await store.claim_due("linkedin", limit=3, lease_s=300, now=NOW)

    recovered = await store.claim_due(
        "linkedin", limit=3, lease_s=300, now=NOW + timedelta(seconds=301)
    )
    assert len(recovered) == 3


async def test_closed_listings_are_never_claimed(store, seeded) -> None:
    """Closed is terminal for scheduling, which is what the partial index on
    `state <> 1` encodes. Over time closed listings dominate the table, and a
    scheduler that walked past them would spend its budget on history."""
    await store.apply_verdict(
        "linkedin:2",
        Verdict(state=Liveness.CLOSED, kind=ProbeKind.HTTP_GONE, confidence=1.0, observed_at=NOW),
        next_check_at=NOW - timedelta(seconds=1),
        now=NOW,
    )
    claimed = await store.claim_due("linkedin", limit=10, lease_s=300, now=NOW)
    assert claimed == []


async def test_claiming_is_scoped_to_one_source(store) -> None:
    """Quota is per source (56% of apply URLs on one host), so the sweeper
    works one source at a time against that source's budget."""
    await seed_many(store, 3, source="linkedin")
    await seed_many(store, 3, source="unstop")

    linkedin = await store.claim_due("linkedin", limit=10, lease_s=300, now=NOW)
    assert {claim.listing.source for claim in linkedin} == {"linkedin"}
    assert len(linkedin) == 3


async def test_the_highest_priority_work_is_claimed_first(store, pool) -> None:
    """Priority is expected harm — impressions times the chance of having
    closed since the last check. Claiming in that order is what makes a budget
    smaller than the corpus still cover most of what users see.

    **This test used to write `priority` itself**, which is how a column that
    production never wrote survived review: the test supplied the one input
    the system did not. It now sets only what the sweeper really has —
    impressions, and when the row was last checked — so the ordering has to
    come out of the data rather than out of the fixture.
    """
    await seed_many(store, 5)
    # All checked at the same moment, so impressions alone decide.
    await pool.execute(
        "UPDATE listing_liveness SET impressions = substring(stable_job_id from '[0-9]+$')::int, "
        "last_checked_at = $1",
        NOW - timedelta(days=7),
    )

    claimed = await store.claim_due("linkedin", limit=2, lease_s=300, now=NOW)
    assert [c.listing.stable_job_id for c in claimed] == ["linkedin:4", "linkedin:3"]


async def test_a_listing_never_checked_outranks_one_just_checked(store, pool) -> None:
    """No evidence is maximal expected harm.

    A listing nobody has ever probed gets its full impressions, so the long
    tail of a rate-limited source reaches the head of the queue instead of
    queueing behind rows whose state is already known. A popular listing
    checked a minute ago has almost no chance of having closed since, however
    popular it is — which is why 10,000 impressions can rank below 1.
    """
    await seed_many(store, 2)
    await pool.execute(
        "UPDATE listing_liveness SET impressions = 10000, last_checked_at = $1 "
        "WHERE stable_job_id = 'linkedin:0'",
        NOW - timedelta(minutes=1),
    )
    await pool.execute(
        "UPDATE listing_liveness SET impressions = 1, last_checked_at = NULL "
        "WHERE stable_job_id = 'linkedin:1'"
    )

    claimed = await store.claim_due("linkedin", limit=2, lease_s=300, now=NOW)
    assert [c.listing.stable_job_id for c in claimed] == ["linkedin:1", "linkedin:0"]


async def test_the_batch_comes_back_in_priority_order_not_update_order(store, pool) -> None:
    """**Order inside the batch is load-bearing, and used not to be.**

    The claim query selected the right rows — `ORDER BY priority DESC` inside
    the CTE — and then returned them in whatever order the UPDATE happened to
    touch them, because `RETURNING` promises no order at all. It passed most
    of the time and failed about one run in five.

    That is not only a flaky test. The sweeper stops partway through a batch
    when the source's quota runs out (§7), so the tail of the batch is
    precisely what goes unprobed. Returning the highest-harm listing last
    means spending the budget on the cheapest work in the batch, which is the
    exact inversion the √-rule exists to prevent.
    """
    await seed_many(store, 20)
    await pool.execute(
        "UPDATE listing_liveness SET impressions = substring(stable_job_id from '[0-9]+$')::int, "
        "last_checked_at = $1",
        NOW - timedelta(days=7),
    )

    claimed = await store.claim_due("linkedin", limit=20, lease_s=300, now=NOW)
    impressions = [claim.impressions for claim in claimed]
    assert impressions == sorted(impressions, reverse=True)


async def test_nothing_due_claims_nothing(store) -> None:
    await seed_many(store, 2)
    assert (
        await store.claim_due("linkedin", limit=10, lease_s=300, now=NOW - timedelta(days=1)) == []
    )


async def test_a_claimed_listing_carries_what_a_probe_needs(store) -> None:
    """And the scheduling state travels *beside* it, never inside it.

    A `Claim` is a `Listing` plus the two numbers the sweeper needs to put the
    row back — popularity for the sqrt-rule, failure count for backoff. Keeping
    them off `Listing` is what stops a probe adapter reaching for them.
    """
    await seed_many(store, 1)
    claim = (await store.claim_due("linkedin", limit=1, lease_s=300, now=NOW))[0]

    assert claim.listing.apply_url.startswith("https://")
    assert claim.listing.source_class is SourceClass.HARD
    assert claim.impressions == 0
    assert claim.consecutive_fail == 0
    probe_fields = set(type(claim.listing).__dataclass_fields__)
    assert not probe_fields & {"impressions", "consecutive_fail"}
