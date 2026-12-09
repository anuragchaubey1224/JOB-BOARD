"""The sweeper against real Postgres and real Redis.

The unit tests prove the sweeper's decisions. These prove the parts a double
cannot: that `SKIP LOCKED` keeps concurrent sweepers off each other's work,
that one closure propagates all the way to the set the gate reads, and that
the bookkeeping the store does mechanically — `check_count`,
`consecutive_fail`, `closed_at` — actually lands.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from tests.sweeper.conftest import ScriptedFetcher, Ticking, ok

from liveness.domain.enums import Liveness, SourceClass
from liveness.domain.models import Job, Listing
from liveness.gate.gate import LivenessGate
from liveness.gate.models import DeckItem
from liveness.probes.http import FetchFailed, Response
from liveness.store.writer import LivenessWriter
from liveness.sweeper.plan import plan_source
from liveness.sweeper.sweeper import Sweeper

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
DUE = NOW - timedelta(seconds=1)


async def seed(store, n: int = 5, *, source: str = "linkedin") -> list[Listing]:
    await store.upsert_source_policy(
        source,
        source_class=SourceClass.HARD,
        rps_limit=5.0,
        daily_limit=50_000,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=1_209_600,
    )
    listings = []
    for i in range(1, n + 1):
        job = Job(
            job_key=f"jobkey{i:010d}",
            title_norm=f"engineer {i}",
            company_key="acme",
            location_norm="bangalore",
            first_seen_at=NOW - timedelta(days=5),
        )
        await store.upsert_job(job)
        listing = Listing(
            stable_job_id=f"{source}:{i}",
            job_key=job.job_key,
            source=source,
            source_class=SourceClass.HARD,
            apply_url=f"https://{source}.example/jobs/{i}",
            ats_board=None,
        )
        await store.upsert_listing(listing, next_check_at=DUE)
        listings.append(listing)
    return listings


def sweeper_for(store, cache, fetcher) -> Sweeper:
    return Sweeper(
        store, LivenessWriter(store, cache), fetcher, clock=Ticking(), jitter=lambda: 0.0
    )


# --------------------------------------------------------------- the round trip


async def test_a_closure_travels_from_a_404_to_the_gate(store, redis_cache, pool) -> None:
    """R1 and R2 through the whole stack in one test.

    Five jobs, one of them gone. One sweep, one write, and the job is absent
    from a deck that was assembled before the sweep ran — with no per-user
    work, because there is no per-user state to do work on.
    """
    listings = await seed(store, 5)
    await redis_cache.rebuild_closed([])  # a cold cache would refuse to answer

    fetcher = ScriptedFetcher({listing.apply_url: ok(listing.apply_url) for listing in listings})
    fetcher.script(listings[2].apply_url, Response(status=404, final_url="x", text=""))

    plan = await plan_source(store, (await store.source_policies())[0])
    result = await sweeper_for(store, redis_cache, fetcher).sweep(plan, now=NOW)

    assert result.probed == 5
    assert result.closed == ["jobkey0000000003"]

    verdict = await store.job_verdict("jobkey0000000003")
    assert verdict.state is Liveness.CLOSED
    assert verdict.closed_at is not None

    gate = LivenessGate(redis_cache, store, jobs_shown=5)
    deck = await gate.filter_deck(
        [DeckItem(job_key=listing.job_key, rank=i) for i, listing in enumerate(listings)]
    )
    assert [job.job_key for job in deck.items] == [
        "jobkey0000000001",
        "jobkey0000000002",
        "jobkey0000000004",
        "jobkey0000000005",
    ]
    assert deck.removed == ("jobkey0000000003",)


async def test_the_bookkeeping_lands_in_the_row(store, redis_cache, pool) -> None:
    """`check_count`, `last_checked_at` and `next_check_at` are what the next
    cycle reads, so a sweeper that probes without updating them probes the
    same listing forever."""
    listings = await seed(store, 1)
    fetcher = ScriptedFetcher({listings[0].apply_url: ok(listings[0].apply_url)})

    plan = await plan_source(store, (await store.source_policies())[0])
    await sweeper_for(store, redis_cache, fetcher).sweep(plan, now=NOW)

    row = await pool.fetchrow(
        "SELECT check_count, consecutive_fail, last_checked_at, next_check_at, state "
        "FROM listing_liveness WHERE stable_job_id = 'linkedin:1'"
    )
    assert row["check_count"] == 1
    assert row["consecutive_fail"] == 0
    assert row["last_checked_at"] == NOW
    assert row["next_check_at"] > NOW
    assert row["state"] == int(Liveness.OPEN)


async def test_a_failing_source_backs_off_instead_of_hammering(store, redis_cache, pool) -> None:
    """Three cycles against a source that is down. `consecutive_fail` climbs,
    the interval doubles, and nothing is ever marked closed — which is the
    §8 row this whole part exists to make true."""
    listings = await seed(store, 1)
    fetcher = ScriptedFetcher({listings[0].apply_url: FetchFailed("connection reset")})
    sweeper = sweeper_for(store, redis_cache, fetcher)

    intervals = []
    for attempt in range(3):
        at = NOW + timedelta(days=attempt * 30)  # far enough that it is due again
        plan = await plan_source(store, (await store.source_policies())[0])
        await sweeper.sweep(plan, now=at)
        row = await pool.fetchrow(
            "SELECT consecutive_fail, next_check_at, state FROM listing_liveness "
            "WHERE stable_job_id = 'linkedin:1'"
        )
        assert row["consecutive_fail"] == attempt + 1
        assert row["state"] == int(Liveness.UNCERTAIN)
        intervals.append((row["next_check_at"] - at).total_seconds())

    assert intervals == [900.0, 1_800.0, 3_600.0]


async def test_an_answer_resets_the_backoff(store, redis_cache, pool) -> None:
    listings = await seed(store, 1)
    fetcher = ScriptedFetcher({listings[0].apply_url: FetchFailed("down")})
    sweeper = sweeper_for(store, redis_cache, fetcher)
    plan = await plan_source(store, (await store.source_policies())[0])
    await sweeper.sweep(plan, now=NOW)

    fetcher.script(listings[0].apply_url, ok(listings[0].apply_url))
    await sweeper.sweep(plan, now=NOW + timedelta(days=1))

    assert (
        await pool.fetchval(
            "SELECT consecutive_fail FROM listing_liveness WHERE stable_job_id = 'linkedin:1'"
        )
        == 0
    )


# --------------------------------------------------------------- concurrency


async def test_concurrent_sweepers_never_probe_the_same_listing(store, redis_cache) -> None:
    """The claim that replaces a message broker.

    Six sweepers, forty due listings, one query. If `SKIP LOCKED` or the lease
    were wrong this would show up as a listing fetched twice — which on a real
    source is quota spent to learn something already known, and at scale is
    how a polite sweeper becomes an impolite one.
    """
    listings = await seed(store, 40)
    fetchers = [
        ScriptedFetcher({listing.apply_url: ok(listing.apply_url) for listing in listings})
        for _ in range(6)
    ]
    policy = (await store.source_policies())[0]
    plans = [await plan_source(store, policy) for _ in fetchers]

    await asyncio.gather(
        *(
            sweeper_for(store, redis_cache, fetcher).sweep(plan, limit=40, now=NOW)
            for fetcher, plan in zip(fetchers, plans, strict=True)
        )
    )

    fetched = [url for fetcher in fetchers for url in fetcher.urls]
    assert len(fetched) == len(set(fetched)) == 40


async def test_a_lease_returns_abandoned_work(store, redis_cache, pool) -> None:
    """A worker that dies mid-batch strands nothing: the lease expires and the
    listings become due again. At-least-once is the safe direction — probing
    twice costs a request, skipping costs a user a dead application."""
    await seed(store, 3)
    claimed = await store.claim_due("linkedin", limit=3, lease_s=300, now=NOW)
    assert len(claimed) == 3
    assert await store.claim_due("linkedin", limit=3, lease_s=300, now=NOW) == []

    recovered = await store.claim_due(
        "linkedin", limit=3, lease_s=300, now=NOW + timedelta(seconds=301)
    )
    assert len(recovered) == 3


# --------------------------------------------------------------- tier A


async def test_a_board_sweep_closes_what_the_feed_stopped_listing(store, redis_cache, pool) -> None:
    """One request for a whole board, and the closures are authoritative:
    confidence 1.0, because the feed is the employer's own list of what is
    open rather than an inference from a page."""
    await store.upsert_source_policy(
        "greenhouse",
        source_class=SourceClass.AUTHORITATIVE,
        rps_limit=2.0,
        daily_limit=50_000,
        lambda_per_day=0.004,
        min_ttl_s=900,
        max_ttl_s=86_400,
    )
    for i in (1, 2, 3):
        await store.upsert_job(
            Job(
                job_key=f"jobkey{i:010d}",
                title_norm=f"engineer {i}",
                company_key="acme",
                location_norm="remote",
                first_seen_at=NOW - timedelta(days=5),
            )
        )
        await store.upsert_listing(
            Listing(
                stable_job_id=f"greenhouse:{i}",
                job_key=f"jobkey{i:010d}",
                source="greenhouse",
                source_class=SourceClass.AUTHORITATIVE,
                apply_url=f"https://boards.greenhouse.io/acme/jobs/{i}",
                ats_board="acme",
                ats_req_id=str(i),
            ),
            next_check_at=DUE,
        )
    await redis_cache.rebuild_closed([])

    url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    fetcher = ScriptedFetcher({url: ok(url, json.dumps({"jobs": [{"id": 1}, {"id": 3}]}))})

    policy = next(p for p in await store.source_policies() if p.source == "greenhouse")
    plan = await plan_source(store, policy)
    result = await sweeper_for(store, redis_cache, fetcher).sweep(plan, now=NOW)

    assert result.feed_reads == 1
    assert result.requests == 1
    assert result.verdicts == 3
    assert result.closed == ["jobkey0000000002"]
    assert await redis_cache.closed_among(
        ["jobkey0000000001", "jobkey0000000002", "jobkey0000000003"]
    ) == {"jobkey0000000002"}


# --------------------------------------------------------------- the cycle


async def test_a_cycle_sweeps_every_enabled_source(store, redis_cache) -> None:
    await seed(store, 2, source="linkedin")
    await seed(store, 2, source="unstop")
    await store.upsert_source_policy(
        "disabled-source",
        source_class=SourceClass.HARD,
        rps_limit=1.0,
        daily_limit=10,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=86_400,
        enabled=False,
    )
    fetcher = ScriptedFetcher(
        {
            f"https://{source}.example/jobs/{i}": ok(f"https://{source}.example/jobs/{i}")
            for source in ("linkedin", "unstop")
            for i in (1, 2)
        }
    )

    results = await sweeper_for(store, redis_cache, fetcher).run_cycle(now=NOW)

    assert {r.source for r in results} == {"linkedin", "unstop"}
    assert sum(r.probed for r in results) == 4
