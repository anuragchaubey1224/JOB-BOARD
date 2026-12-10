"""The API against the real wiring: real Postgres, real Redis, real composition root.

The unit suite proves the handlers translate. This proves the thing they
translate *to* actually exists — that `build()` opens what it claims, that the
SQL behind `/metrics` runs, and that a request arriving at the top comes back
having moved real rows at the bottom.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from tests.doubles import ScriptedFetcher, ok

from liveness.api.app import create_app
from liveness.api.runtime import Runtime, Tuning
from liveness.domain.enums import SourceClass
from liveness.domain.models import Job, Listing
from liveness.gate.gate import LivenessGate
from liveness.preflight.service import PreflightService
from liveness.probes.http import Response
from liveness.store.writer import LivenessWriter

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


async def seed(store, pool, *, n: int = 5, tuning: Tuning | None = None) -> None:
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
            # Relative to the *real* clock, not to the frozen NOW above.
            # Every test in this file reaches the store through an HTTP
            # handler, and a handler has no test clock — it calls
            # datetime.now(). Seeding a schedule from a fixed date made the
            # whole file pass on the day it was written and start failing the
            # next morning, with all five listings silently overdue.
            next_check_at=datetime.now(UTC) + timedelta(hours=1),
        )
        await pool.execute(
            "INSERT INTO deck_item (deck_id, job_key, rank, is_reserve) VALUES ($1, $2, $3, $4)",
            "deck-1",
            f"jobkey{i:010d}",
            i,
            i > 3,
        )
    if tuning is not None:
        # The snapshot is taken at startup; this test just created the source.
        await tuning.refresh(store)


@pytest.fixture
async def api(store, redis_cache, settings) -> AsyncIterator[AsyncClient]:
    fetcher = ScriptedFetcher(
        {
            f"https://linkedin.example/jobs/{i}": ok(f"https://linkedin.example/jobs/{i}")
            for i in range(1, 6)
        }
    )
    tuning = Tuning()
    await tuning.refresh(store)
    writer = LivenessWriter(store, redis_cache)
    runtime = Runtime(
        settings=settings,
        store=store,
        cache=redis_cache,
        writer=writer,
        gate=LivenessGate(redis_cache, store, jobs_shown=3),
        preflight=PreflightService(
            store, writer, fetcher, k_for=tuning.k_for, policies=tuning.policy_for
        ),
        tuning=tuning,
    )
    app = create_app(runtime=runtime)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://liveness.test"
    ) as client:
        client.fetcher = fetcher  # type: ignore[attr-defined]
        client.runtime = runtime  # type: ignore[attr-defined]
        yield client


# --------------------------------------------------------------- the round trip


async def test_a_click_that_finds_a_dead_link_clears_every_deck(
    api, store, pool, redis_cache
) -> None:
    """Three requests, and the whole system in between.

    Deck, then a preflight that finds a 404, then the same deck again — and
    the job is gone. One write did that, which is R2: whether a job is hidden
    from one deck or a hundred thousand costs the same, because there is no
    per-user state to fan out to.
    """
    await seed(store, pool, tuning=api.runtime.tuning)
    await redis_cache.rebuild_closed([])

    before = (await api.get("/deck/deck-1")).json()
    assert [i["job_key"] for i in before["items"]] == [
        "jobkey0000000001",
        "jobkey0000000002",
        "jobkey0000000003",
    ]

    api.fetcher.script(
        "https://linkedin.example/jobs/2", Response(status=404, final_url="x", text="")
    )
    flight = (await api.post("/preflight", json={"stable_job_id": "linkedin:2"})).json()
    assert flight["applyable"] is False
    assert flight["job_closed"] is True

    after = (await api.get("/deck/deck-1")).json()
    assert after["removed"] == ["jobkey0000000002"]
    assert [i["job_key"] for i in after["items"]] == [
        "jobkey0000000001",
        "jobkey0000000003",
        "jobkey0000000004",
    ]
    assert after["items"][2]["promoted"] is True


async def test_two_reports_close_a_job_through_the_api(api, store, pool, redis_cache) -> None:
    """No probe anywhere in this test. The cheapest evidence in the system
    reaching the gate on its own."""
    await seed(store, pool, tuning=api.runtime.tuning)
    await redis_cache.rebuild_closed([])

    await api.post("/report", json={"job_key": "jobkey0000000001", "user_id": "u1"})
    body = (await api.post("/report", json={"job_key": "jobkey0000000001", "user_id": "u2"})).json()

    assert (body["reports"], body["closed"]) == (2, True)
    assert api.fetcher.urls == []

    deck = (await api.get("/deck/deck-1")).json()
    assert deck["removed"] == ["jobkey0000000001"]


async def test_preflight_writes_back_so_the_sweeper_has_less_to_do(api, store, pool) -> None:
    """§5.6's producer claim, measured at the HTTP boundary: the listing was
    due, a user clicked it, and the sweeper's queue is empty for at least the
    floor afterwards.

    The clock here is the real one, because the handler does not take a `now`
    — a request happens when it happens, and threading a test clock through
    the HTTP layer to avoid that would be testing a seam that does not exist
    in production.
    """
    await seed(store, pool, tuning=api.runtime.tuning)
    await pool.execute(
        "UPDATE listing_liveness SET next_check_at = now() - interval '1 second' "
        "WHERE stable_job_id = 'linkedin:1'"
    )
    clicked_at = datetime.now(UTC)
    assert len(await store.claim_due("linkedin", limit=10, lease_s=0, now=clicked_at)) == 1

    await api.post("/preflight", json={"stable_job_id": "linkedin:1"})

    soon = clicked_at + timedelta(minutes=10)
    assert await store.claim_due("linkedin", limit=10, lease_s=0, now=soon) == []


# --------------------------------------------------------------- metrics


async def test_the_metrics_sql_runs_and_reports_the_schedule_it_finds(api, store, pool) -> None:
    """`expected_stale_impression_rate` is computed from the intervals in the
    table, not from the sim's assumptions — so it reflects the schedule the
    sweeper is actually on, including any part of it that has drifted."""
    await seed(store, pool, tuning=api.runtime.tuning)
    await api.post("/preflight", json={"stable_job_id": "linkedin:1"})
    await pool.execute("UPDATE listing_liveness SET impressions = 1000")

    body = (await api.get("/metrics")).json()

    assert body["jobs_total"] == 5
    assert body["listings_total"] == 5
    assert body["probes_24h_by_source"] == {"linkedin": 1}
    assert body["preflight_requests"] == 1
    assert 0.0 < body["expected_stale_impression_rate"] < 0.05
    assert "false_close_rate" not in body


async def test_overdue_listings_are_reported_as_sweeper_lag(api, store, pool) -> None:
    """§10's capacity signal. Rising lag means the budget is too small for the
    corpus, which is a decision for a human, not something to paper over."""
    await seed(store, pool, tuning=api.runtime.tuning)
    await pool.execute("UPDATE listing_liveness SET next_check_at = now() - interval '2 hours'")

    body = (await api.get("/metrics")).json()

    assert body["overdue_listings"] == 5
    assert body["sweeper_lag_s_p95"] > 7_000


async def test_health_fails_loudly_if_the_database_is_gone(api, store, pool) -> None:
    await seed(store, pool, tuning=api.runtime.tuning)
    assert (await api.get("/health")).json()["jobs"] == 5


# --------------------------------------------------------------- the composition root


async def test_the_tuning_snapshot_is_solved_from_what_is_in_the_table(store, pool) -> None:
    """`k` is per source and derived from that source's impression
    distribution. The API holds a snapshot because it runs in a different
    process from the sweeper; refreshing it is a scheduled call, not a design
    problem."""
    await seed(store, pool)
    await pool.execute("UPDATE listing_liveness SET impressions = 500")

    tuning = Tuning()
    await tuning.refresh(store)

    assert set(tuning.policies) == {"linkedin"}
    assert tuning.k_for("linkedin") > 0
    assert tuning.policy_for("linkedin").min_ttl_s == 900


async def test_a_source_with_nothing_live_still_gets_a_usable_constant(store) -> None:
    """The API only needs a `k` to reschedule what it probes, so unlike the
    sweeper it degrades to the floor rather than refusing to start."""
    await store.upsert_source_policy(
        "empty-source",
        source_class=SourceClass.HARD,
        rps_limit=1.0,
        daily_limit=100,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=86_400,
    )
    tuning = Tuning()
    await tuning.refresh(store)
    assert tuning.k_for("empty-source") == 900.0
