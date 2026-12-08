"""Fixtures for storage tests.

Function-scoped and torn down each time.  A session-scoped pool would be faster
and would also share an event loop across tests, which is the usual way an
async suite starts failing in an order-dependent way that nobody can reproduce.

Tables are truncated rather than dropped: migrations run once, so what the
tests exercise is the schema as it is actually created, not one rebuilt a
hundred times by a different path than production uses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from redis.asyncio import Redis

from liveness.config import Settings
from liveness.domain.enums import ProbeKind, SourceClass
from liveness.domain.models import Job, Listing
from liveness.store.pg import PostgresLivenessStore
from liveness.store.redis_cache import RedisLivenessCache

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

_TABLES = (
    "probe_log",
    "user_report",
    "deck_item",
    "job_liveness",
    "listing_liveness",
    "job",
    "source_policy",
)


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture
async def pool(settings: Settings) -> AsyncIterator[asyncpg.Pool]:
    try:
        created = await asyncpg.create_pool(settings.store.postgres_dsn, min_size=1, max_size=8)
    except OSError as exc:  # pragma: no cover - depends on the machine
        pytest.skip(f"postgres unavailable: {exc}. Run `make up`.")
    assert created is not None
    try:
        yield created
    finally:
        await created.close()


@pytest.fixture
async def store(pool: asyncpg.Pool) -> AsyncIterator[PostgresLivenessStore]:
    instance = PostgresLivenessStore(pool)
    await instance.migrate()
    await pool.execute(f"TRUNCATE {', '.join(_TABLES)} RESTART IDENTITY CASCADE")
    yield instance


@pytest.fixture
async def redis_client(settings: Settings) -> AsyncIterator[Redis]:
    client = Redis.from_url(settings.store.redis_url, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:  # pragma: no cover - depends on the machine
        await client.aclose()
        pytest.skip(f"redis unavailable: {exc}. Run `make up`.")
    await client.flushdb()
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def redis_cache(redis_client: Redis) -> RedisLivenessCache:
    return RedisLivenessCache(redis_client, closed_set_key="closed:test")


# --------------------------------------------------------------- seeding


@pytest.fixture
async def seeded(store: PostgresLivenessStore) -> dict[str, object]:
    """One job with three listings: a Greenhouse feed and two aggregators.

    The shape the rollup's headline claim is about — one authoritative source
    and several that only echo it.
    """
    await store.upsert_source_policy(
        "greenhouse",
        source_class=SourceClass.AUTHORITATIVE,
        rps_limit=2.0,
        daily_limit=50_000,
        lambda_per_day=0.004,  # measured median age at delivery: 116 days
        min_ttl_s=900,
        max_ttl_s=86_400,
    )
    await store.upsert_source_policy(
        "linkedin",
        source_class=SourceClass.HARD,
        rps_limit=0.2,
        daily_limit=5_000,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=1_209_600,
    )
    await store.upsert_source_policy(
        "unstop",
        source_class=SourceClass.HARD,
        rps_limit=0.5,
        daily_limit=5_000,
        lambda_per_day=0.6,  # measured median age at delivery: 0.4 days
        min_ttl_s=900,
        max_ttl_s=86_400,
    )

    job = Job(
        job_key="jobkey0000000001",
        title_norm="backend engineer",
        company_key="acme",
        location_norm="bangalore",
        first_seen_at=NOW - timedelta(days=3),
    )
    await store.upsert_job(job)

    listings = [
        Listing(
            stable_job_id="greenhouse:1",
            job_key=job.job_key,
            source="greenhouse",
            source_class=SourceClass.AUTHORITATIVE,
            apply_url="https://boards.greenhouse.io/acme/jobs/1",
            ats_board="acme",
            ats_req_id="1",
        ),
        Listing(
            stable_job_id="linkedin:2",
            job_key=job.job_key,
            source="linkedin",
            source_class=SourceClass.HARD,
            apply_url="https://www.linkedin.com/jobs/view/2",
        ),
        Listing(
            stable_job_id="unstop:3",
            job_key=job.job_key,
            source="unstop",
            source_class=SourceClass.HARD,
            apply_url="https://unstop.com/jobs/3",
        ),
    ]
    for listing in listings:
        await store.upsert_listing(listing, next_check_at=NOW - timedelta(seconds=1))

    return {"job": job, "listings": listings, "probe_kind": ProbeKind}
