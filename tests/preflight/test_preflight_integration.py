"""Preflight against real Postgres and real Redis.

What a double cannot show: that the freshness decision reads the same column
the sweeper writes, that a preflight closure reaches the set the gate reads,
and that a click really does take work off the sweeper's queue.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.doubles import ScriptedFetcher, Ticking, ok

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import Job, Listing, Verdict
from liveness.gate.gate import LivenessGate
from liveness.gate.models import DeckItem
from liveness.preflight.freshness import Reason
from liveness.preflight.service import PreflightService
from liveness.probes.http import Response
from liveness.store.writer import LivenessWriter
from liveness.sweeper.plan import plan_source
from liveness.sweeper.sweeper import Sweeper

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
URL = "https://linkedin.example/jobs/1"


async def seed(store, *, n: int = 1, next_check_at: datetime | None = None) -> None:
    await store.upsert_source_policy(
        "linkedin",
        source_class=SourceClass.HARD,
        rps_limit=5.0,
        daily_limit=50_000,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=1_209_600,
    )
    for i in range(1, n + 1):
        await store.upsert_job(
            Job(
                job_key=f"jobkey{i:010d}",
                title_norm=f"engineer {i}",
                company_key="acme",
                location_norm="bangalore",
                first_seen_at=NOW - timedelta(days=5),
            )
        )
        await store.upsert_listing(
            Listing(
                stable_job_id=f"linkedin:{i}",
                job_key=f"jobkey{i:010d}",
                source="linkedin",
                source_class=SourceClass.HARD,
                apply_url=f"https://linkedin.example/jobs/{i}",
            ),
            next_check_at=next_check_at or (NOW + timedelta(hours=1)),
        )


def preflight_for(store, cache, fetcher, *, k: float = 500_000.0) -> PreflightService:
    policies: dict[str, object] = {}

    async def load() -> None:  # pragma: no cover - helper
        for policy in await store.source_policies():
            policies[policy.source] = policy

    return PreflightService(
        store,
        LivenessWriter(store, cache),
        fetcher,
        k_for=lambda _source: k,
        policies=lambda source: policies[source],
        jitter=lambda: 0.0,
    ), load


# --------------------------------------------------------------- the decision reads truth


async def test_a_sweep_makes_the_next_click_free(store, redis_cache, pool) -> None:
    """The two halves of §5.6 meeting: the sweeper writes `last_checked_at`,
    and preflight reads the same column. Nothing was added to make this
    happen — the "cache" is a column that already existed."""
    await seed(store, next_check_at=NOW - timedelta(seconds=1))
    sweep_fetcher = ScriptedFetcher({URL: ok(URL)})
    plan = await plan_source(store, (await store.source_policies())[0])
    await Sweeper(store, LivenessWriter(store, redis_cache), sweep_fetcher, clock=Ticking()).sweep(
        plan, now=NOW
    )

    click_fetcher = ScriptedFetcher()  # anything it fetches is an assertion failure
    service, load = preflight_for(store, redis_cache, click_fetcher)
    await load()

    result = await service.check("linkedin:1", now=NOW + timedelta(seconds=60))

    assert result.probed is False
    assert result.reason is Reason.FRESH
    assert click_fetcher.urls == []


async def test_a_listing_nobody_has_swept_yet_is_always_probed(store, pool, redis_cache) -> None:
    """The first click on a freshly ingested job always costs a request, and
    it arrives there by the *state* rule rather than the age rule.

    Ingestion writes UNCERTAIN/UNCHECKED on purpose — a source handing us a
    listing again is not a statement that the job is open — so the reason is
    UNCERTAIN, not NEVER_CHECKED. Worth asserting against the real store
    rather than a double, because it is the kind of thing a doubled store
    would happily get wrong in whichever direction the test expected.
    """
    await seed(store)
    assert await pool.fetchval(
        "SELECT state FROM listing_liveness WHERE stable_job_id = 'linkedin:1'"
    ) == int(Liveness.UNCERTAIN)

    fetcher = ScriptedFetcher({URL: ok(URL)})
    service, load = preflight_for(store, redis_cache, fetcher)
    await load()

    result = await service.check("linkedin:1", now=NOW)

    assert result.probed is True
    assert result.reason is Reason.UNCERTAIN


# --------------------------------------------------------------- clicks subsidise the sweep


async def test_a_click_takes_the_listing_off_the_sweeper_s_queue(store, redis_cache, pool) -> None:
    """§5.6's closing claim, measured against the queue itself.

    The listing is due *now*. A user clicks it, preflight probes and writes
    back — and the sweeper's next claim finds nothing to do, because the work
    has already been done by somebody who actually wanted it.
    """
    await seed(store, next_check_at=NOW - timedelta(seconds=1))
    assert len(await store.claim_due("linkedin", limit=10, lease_s=0, now=NOW)) == 1

    fetcher = ScriptedFetcher({URL: ok(URL)})
    service, load = preflight_for(store, redis_cache, fetcher)
    await load()
    await service.check("linkedin:1", now=NOW)

    due_after = await store.claim_due("linkedin", limit=10, lease_s=0, now=NOW)
    assert due_after == []

    next_check = await pool.fetchval(
        "SELECT next_check_at FROM listing_liveness WHERE stable_job_id = 'linkedin:1'"
    )
    assert next_check > NOW


async def test_a_clicked_probe_counts_like_a_swept_one(store, redis_cache, pool) -> None:
    """Same bookkeeping, same interval rule. A click is not a special kind of
    probe — it is a probe the system did not have to guess the timing of."""
    await seed(store)
    fetcher = ScriptedFetcher({URL: ok(URL)})
    service, load = preflight_for(store, redis_cache, fetcher)
    await load()

    await service.check("linkedin:1", now=NOW)

    row = await pool.fetchrow(
        "SELECT check_count, consecutive_fail, last_checked_at, state "
        "FROM listing_liveness WHERE stable_job_id = 'linkedin:1'"
    )
    assert row["check_count"] == 1
    assert row["consecutive_fail"] == 0
    assert row["last_checked_at"] == NOW
    assert row["state"] == int(Liveness.OPEN)
    assert await pool.fetchval("SELECT count(*) FROM probe_log") == 1


# --------------------------------------------------------------- the closure path


async def test_a_closure_found_on_a_click_clears_every_deck(store, redis_cache, pool) -> None:
    """The user who pressed Apply is told immediately, and the same single
    write removes the job from everybody else's board — §5.2 reached through
    the click path instead of the sweeper."""
    await seed(store, n=3)
    await redis_cache.rebuild_closed([])
    fetcher = ScriptedFetcher({URL: Response(status=404, final_url="x", text="")})
    service, load = preflight_for(store, redis_cache, fetcher)
    await load()

    result = await service.check("linkedin:1", now=NOW)

    assert result.applyable is False
    assert result.job_closed is True

    gate = LivenessGate(redis_cache, store, jobs_shown=3)
    deck = await gate.filter_deck([DeckItem(job_key=f"jobkey{i:010d}", rank=i) for i in (1, 2, 3)])
    assert deck.removed == ("jobkey0000000001",)
    assert [item.job_key for item in deck.items] == [
        "jobkey0000000002",
        "jobkey0000000003",
    ]


async def test_a_closed_listing_never_costs_a_request(store, redis_cache) -> None:
    """Terminal. It barely arrives — the gate removed it from the deck first —
    but a deck held open in a browser tab is exactly the path that reaches
    it."""
    await seed(store)
    await store.apply_verdict(
        "linkedin:1",
        Verdict(
            state=Liveness.CLOSED,
            kind=ProbeKind.HTTP_GONE,
            confidence=1.0,
            observed_at=NOW - timedelta(days=2),
        ),
        next_check_at=NOW + timedelta(days=14),
        now=NOW - timedelta(days=2),
    )
    fetcher = ScriptedFetcher()
    service, load = preflight_for(store, redis_cache, fetcher)
    await load()

    result = await service.check("linkedin:1", now=NOW)

    assert result.reason is Reason.CLOSED
    assert result.applyable is False
    assert fetcher.urls == []


# --------------------------------------------------------------- racing the sweeper


async def test_a_listing_the_sweeper_has_leased_is_still_clickable(
    store, redis_cache, pool
) -> None:
    """Preflight does not lease, and more importantly is not blocked by one.

    The sweeper claims a batch and holds it for five minutes. A user clicking
    a job inside that batch must not be told to wait, and must not be answered
    from a stale row — so preflight reads and probes regardless, and the two
    observations compose on the job row rather than fighting over it.
    """
    await seed(store, next_check_at=NOW - timedelta(seconds=1))
    leased = await store.claim_due("linkedin", limit=10, lease_s=300, now=NOW)
    assert [c.stable_job_id for c in leased] == ["linkedin:1"]

    fetcher = ScriptedFetcher({URL: Response(status=404, final_url="x", text="")})
    service, load = preflight_for(store, redis_cache, fetcher)
    await load()

    result = await service.check("linkedin:1", now=NOW + timedelta(seconds=2))

    assert result.probed is True
    assert result.job_closed is True
    verdict = await store.job_verdict("jobkey0000000001")
    assert verdict.state is Liveness.CLOSED
    assert await pool.fetchval("SELECT count(*) FROM probe_log") == 1
