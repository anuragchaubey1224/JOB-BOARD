"""The problem statement, end to end, against real Postgres and real Redis.

Everything up to here has been components. This is the demonstration: five
hundred decks built three weeks ago, one job that closes at the source, one
write, and the job is gone from every one of them.
"""

from __future__ import annotations

import statistics
import time
from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import Job, Listing, Verdict
from liveness.gate.gate import LivenessGate
from liveness.gate.models import DeckItem, GateSource
from liveness.gate.selection import impression_counts
from liveness.store.writer import LivenessWriter

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
ASSEMBLED = NOW - timedelta(days=21)  # decks are precomputed and long-lived
DECKS = 500
DECK_SIZE = 14
POPULAR = "jobkey00popular1"


async def build_world(store, cache) -> list[list[DeckItem]]:
    """One popular job in every deck, plus filler, as decks actually look.

    The impression distribution is a power law: at the design scale the top
    hundred jobs of twenty thousand carry about half of all impressions. A job
    in every deck is that distribution's head, and it is the case where getting
    removal wrong is most expensive.
    """
    await store.upsert_source_policy(
        "greenhouse",
        source_class=SourceClass.AUTHORITATIVE,
        rps_limit=2.0,
        daily_limit=50_000,
        lambda_per_day=0.004,
        min_ttl_s=900,
        max_ttl_s=86_400,
    )

    keys = [POPULAR] + [f"jobkey{i:010d}" for i in range(DECKS * 2)]
    for key in keys:
        await store.upsert_job(
            Job(
                job_key=key,
                title_norm="backend engineer",
                company_key=f"acme-{key[-4:]}",
                location_norm="bangalore",
                first_seen_at=ASSEMBLED,
            )
        )
        await store.upsert_listing(
            Listing(
                stable_job_id=f"greenhouse:{key}",
                job_key=key,
                source="greenhouse",
                source_class=SourceClass.AUTHORITATIVE,
                apply_url=f"https://boards.greenhouse.io/acme/jobs/{key}",
                ats_board="acme",
                ats_req_id=key,
            ),
            next_check_at=NOW,
        )

    decks: list[list[DeckItem]] = []
    for d in range(DECKS):
        filler = [keys[1 + (d * 7 + j) % (len(keys) - 1)] for j in range(DECK_SIZE - 1)]
        items = [DeckItem(POPULAR, rank=1)] + [
            DeckItem(key, rank=rank, is_reserve=rank > 10)
            for rank, key in enumerate(filler, start=2)
        ]
        decks.append(items)

    # Starting the system up includes building the cache from truth. Leaving
    # it out here would have the gate correctly refuse to trust a cold cache
    # and serve every render from Postgres — correct, and not what is being
    # measured.
    await LivenessWriter(store, cache).rebuild_cache()
    return decks


# --------------------------------------------------------------- R1 and R2


async def test_one_write_removes_a_job_from_every_deck(store, redis_cache) -> None:
    """R2, demonstrated rather than asserted.

    The decks were assembled three weeks before the closure and are never
    rewritten. Nothing per-user is invalidated, because nothing per-user holds
    the answer.
    """
    decks = await build_world(store, redis_cache)
    gate = LivenessGate(redis_cache, store)
    writer = LivenessWriter(store, redis_cache)

    before = [await gate.filter_deck(deck) for deck in decks]
    assert all(POPULAR in [i.job_key for i in d.items] for d in before)
    assert all(d.source is GateSource.CACHE for d in before)

    await writer.apply(
        f"greenhouse:{POPULAR}",
        Verdict(state=Liveness.CLOSED, kind=ProbeKind.ATS_FEED, confidence=1.0, observed_at=NOW),
        next_check_at=NOW + timedelta(hours=1),
        now=NOW,
    )

    after = [await gate.filter_deck(deck) for deck in decks]
    assert not any(POPULAR in [i.job_key for i in d.items] for d in after), (
        "the closed job survived in at least one deck"
    )
    assert all(len(d.items) == 10 for d in after), "a reserve failed to fill the gap"
    assert all(d.verified for d in after)


async def test_the_decks_themselves_are_never_touched(store, pool, redis_cache) -> None:
    """The cost of removal does not depend on how many users hold the job.

    This is the test that distinguishes this design from the obvious one.
    Denormalising liveness into decks would mean five hundred updates here —
    and a hundred thousand at the real scale, per closing job.
    """
    decks = await build_world(store, redis_cache)
    await pool.executemany(
        "INSERT INTO deck_item (deck_id, job_key, rank, is_reserve) VALUES ($1, $2, $3, $4)",
        [
            (f"deck-{d}", item.job_key, item.rank, item.is_reserve)
            for d, deck in enumerate(decks)
            for item in deck
        ],
    )
    fingerprint = await pool.fetchval("SELECT count(*), max(rank) FROM deck_item")

    writer = LivenessWriter(store, redis_cache)
    await writer.apply(
        f"greenhouse:{POPULAR}",
        Verdict(state=Liveness.CLOSED, kind=ProbeKind.ATS_FEED, confidence=1.0, observed_at=NOW),
        next_check_at=NOW + timedelta(hours=1),
        now=NOW,
    )

    assert await pool.fetchval("SELECT count(*), max(rank) FROM deck_item") == fingerprint
    assert await pool.fetchval("SELECT count(*) FROM job_liveness WHERE state = 1") == 1


async def test_a_cold_cache_still_hides_closed_jobs(store, redis_client, redis_cache) -> None:
    """R1 does not depend on Redis. Losing the cache entirely costs latency,
    not correctness — which is why it runs without persistence.

    The failure this guards against was found by writing it: a flushed Redis
    is *reachable*, so it answers "nothing is closed" and no fallback fires.
    An empty cache and an unknown cache are only different if the cache can
    say which it is.
    """
    decks = await build_world(store, redis_cache)
    writer = LivenessWriter(store, redis_cache)
    await writer.apply(
        f"greenhouse:{POPULAR}",
        Verdict(state=Liveness.CLOSED, kind=ProbeKind.ATS_FEED, confidence=1.0, observed_at=NOW),
        next_check_at=NOW + timedelta(hours=1),
        now=NOW,
    )

    await redis_client.flushdb()  # as if Redis had restarted

    result = await LivenessGate(redis_cache, store).filter_deck(decks[0])

    assert result.source is GateSource.STORE
    assert POPULAR not in [item.job_key for item in result.items]


async def test_rebuilding_the_cache_restores_the_fast_path(
    store, redis_client, redis_cache
) -> None:
    decks = await build_world(store, redis_cache)
    writer = LivenessWriter(store, redis_cache)
    await writer.apply(
        f"greenhouse:{POPULAR}",
        Verdict(state=Liveness.CLOSED, kind=ProbeKind.ATS_FEED, confidence=1.0, observed_at=NOW),
        next_check_at=NOW + timedelta(hours=1),
        now=NOW,
    )
    await redis_client.flushdb()

    assert await writer.rebuild_cache() == 1

    result = await LivenessGate(redis_cache, store).filter_deck(decks[0])
    assert result.source is GateSource.CACHE
    assert POPULAR not in [item.job_key for item in result.items]


# --------------------------------------------------------------- cost


async def test_impressions_are_a_by_product_of_assembly(store, pool, redis_cache) -> None:
    """§7.3, through the whole path: count at assembly, write once in bulk, and
    never touch a counter on render."""
    decks = await build_world(store, redis_cache)
    counts = impression_counts(decks)

    assert counts[POPULAR] == DECKS
    await store.bump_impressions(counts)

    assert (
        await pool.fetchval("SELECT impressions FROM listing_liveness WHERE job_key = $1", POPULAR)
        == DECKS
    )


async def test_filtering_a_deck_stays_inside_the_render_budget(store, redis_cache) -> None:
    """The gate is one step in a 300-800 ms render, so what matters is that it
    is not a visible fraction of it.

    The ceiling asserted here is loose on purpose — this runs on a laptop,
    against a container, sharing a CPU with the rest of the suite, and a
    benchmark that fails on a busy machine teaches people to ignore failures.
    The number printed is the one worth quoting; the assertion only catches a
    regression of a different order.
    """
    decks = await build_world(store, redis_cache)
    gate = LivenessGate(redis_cache, store)
    await gate.filter_deck(decks[0])  # warm the connection

    samples: list[float] = []
    for deck in decks[:200]:
        started = time.perf_counter()
        await gate.filter_deck(deck)
        samples.append((time.perf_counter() - started) * 1000)

    samples.sort()
    p50 = statistics.median(samples)
    p99 = samples[int(len(samples) * 0.99)]
    print(f"\ngate latency over {len(samples)} decks: p50 {p50:.3f} ms · p99 {p99:.3f} ms")

    assert p99 < 10.0, f"p99 {p99:.3f} ms — an order of magnitude off, not jitter"
