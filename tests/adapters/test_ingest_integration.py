"""Ingest against real Postgres: the mapped rows actually land, and the
sweeper can pick them up without anything else being configured first.
"""

from __future__ import annotations

import json
import pathlib
from datetime import UTC, datetime

import pytest

from liveness.adapters.ingest import DEFAULT_SEEDS, ingest
from liveness.domain.enums import Liveness, SourceClass

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
FIXTURE = pathlib.Path(__file__).parent / "delivery_payload.json"


@pytest.fixture
def payload() -> dict:
    return json.loads(FIXTURE.read_text())


async def test_a_delivery_becomes_jobs_and_listings(store, pool, payload) -> None:
    report = await ingest(store, payload, now=NOW)

    assert report.listings == 10
    assert report.jobs == 9  # the duplicate pair is one job
    assert report.collapsed_jobs == 1
    assert report.listings_per_job > 1.0
    assert [r[0] for r in report.rejected] == ["xx0000000000001"]

    assert await pool.fetchval("SELECT count(*) FROM job") == 9
    assert await pool.fetchval("SELECT count(*) FROM listing_liveness") == 10


async def test_the_duplicate_pair_shares_one_job_row(store, pool, payload) -> None:
    """R2 in the database: two listings, one `job_key`, so one write closes
    both — and it closes them for every user at once, because there is no
    per-user state to fan out to."""
    await ingest(store, payload, now=NOW)

    rows = await pool.fetch(
        "SELECT stable_job_id, source FROM listing_liveness WHERE job_key = "
        "(SELECT job_key FROM job WHERE company_key = 'acmerobotics') ORDER BY stable_job_id"
    )
    assert [(r["stable_job_id"], r["source"]) for r in rows] == [
        ("fd0000000000001", "linkedin"),
        ("zh0000000000001", "zoho"),
    ]


async def test_a_source_nobody_configured_gets_a_policy_on_arrival(store, pool, payload) -> None:
    """A new careers page should not wait for a human to write a row before
    anything checks it. §4.4's argument for policy-as-data cuts both ways:
    tunable without a deploy, and usable without one."""
    report = await ingest(store, payload, now=NOW)

    assert "careers:careers.fernhollow.ai" in report.sources_created
    row = await pool.fetchrow(
        "SELECT source_class, rps_limit, min_ttl_s FROM source_policy WHERE source = $1",
        "careers:careers.fernhollow.ai",
    )
    seed = DEFAULT_SEEDS[SourceClass.SCRAPEABLE]
    assert row["source_class"] == SourceClass.SCRAPEABLE
    assert row["rps_limit"] == pytest.approx(seed.rps_limit)
    assert row["min_ttl_s"] == seed.min_ttl_s


async def test_an_existing_policy_is_never_overwritten_by_a_seed(store, pool, payload) -> None:
    """A seed is a starting point. Clobbering a tuned row every time a job
    arrives would make tuning impossible to keep."""
    await store.upsert_source_policy(
        "linkedin",
        source_class=SourceClass.HARD,
        rps_limit=0.05,  # somebody tightened this after getting blocked
        daily_limit=900,
        lambda_per_day=0.044,
        min_ttl_s=7_200,
        max_ttl_s=1_209_600,
    )
    report = await ingest(store, payload, now=NOW)

    assert "linkedin" not in report.sources_created
    assert await pool.fetchval(
        "SELECT rps_limit FROM source_policy WHERE source = 'linkedin'"
    ) == pytest.approx(0.05)


async def test_new_listings_are_due_immediately_and_uncertain(store, pool, payload) -> None:
    """We have never checked these and have no evidence about them at all.
    UNCERTAIN is the honest state, and `next_check_at = now` is the honest
    schedule — the sweeper puts them on the real √-rule the moment it has one
    observation."""
    await ingest(store, payload, now=NOW)

    states = await pool.fetch("SELECT DISTINCT state FROM listing_liveness")
    assert [r["state"] for r in states] == [Liveness.UNCERTAIN]

    due = await store.claim_due("linkedin", limit=10, lease_s=0, now=NOW)
    assert len(due) == 2


async def test_the_authoritative_listings_carry_their_board(store, pool, payload) -> None:
    """The batching key, in the column §4.2 put an index on. Two Northwind
    requisitions share a board, so one feed read verifies both."""
    await ingest(store, payload, now=NOW)

    rows = await pool.fetch(
        "SELECT ats_board, count(*) AS n FROM listing_liveness "
        "WHERE ats_board IS NOT NULL GROUP BY ats_board ORDER BY ats_board"
    )
    assert {r["ats_board"]: r["n"] for r in rows} == {
        "brightwave": 1,
        "northwind": 2,
        "pinecrest": 1,
    }


async def test_ingesting_the_same_delivery_twice_changes_nothing(store, pool, payload) -> None:
    """Deliveries overlap — a job stays in the inbox for days. Idempotence is
    what makes a re-run safe, and it comes free from content-addressed keys."""
    first = await ingest(store, payload, now=NOW)
    second = await ingest(store, payload, now=NOW)

    assert (second.jobs, second.listings) == (first.jobs, first.listings)
    assert await pool.fetchval("SELECT count(*) FROM job") == 9
    assert await pool.fetchval("SELECT count(*) FROM listing_liveness") == 10
    assert second.sources_created == []


async def test_identity_holds_across_two_deliveries(store, pool, payload) -> None:
    """**The reason `company_keys()` exists.**

    The two halves of the duplicate pair arrived two days apart in the real
    corpus, so collapsing them within one delivery is not enough. The resolver
    is seeded from what is already stored, so the second delivery lands on the
    job the first one created.
    """
    first_only = {"batches": [{"jobs": [payload["batches"][1]["jobs"][0]]}]}  # zoho
    second_only = {"batches": [{"jobs": [payload["batches"][1]["jobs"][1]]}]}  # linkedin

    await ingest(store, first_only, now=NOW)
    assert await pool.fetchval("SELECT count(*) FROM job") == 1

    await ingest(store, second_only, now=NOW)
    assert await pool.fetchval("SELECT count(*) FROM job") == 1
    assert await pool.fetchval("SELECT count(*) FROM listing_liveness") == 2
    assert await pool.fetchval("SELECT company_key FROM job") == "acmerobotics"


async def test_a_posting_older_than_the_delivery_keeps_its_own_age(store, pool, payload) -> None:
    """The survival prior (§6, Tier C) is a function of real age. Dating a
    116-day-old posting from the day we noticed it would make every stale job
    look new — which is the error this whole system exists to prevent."""
    await ingest(store, payload, now=NOW)

    posted = await pool.fetchval(
        "SELECT posted_at FROM listing_liveness WHERE stable_job_id = 'gh0000000000002'"
    )
    assert posted == datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
