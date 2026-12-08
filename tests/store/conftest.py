"""Seeding for storage tests.

The infrastructure fixtures (`pool`, `store`, `redis_cache`) live in
`tests/conftest.py` so the gate tests can use them too.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import ProbeKind, SourceClass
from liveness.domain.models import Job, Listing
from liveness.store.pg import PostgresLivenessStore

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


@pytest.fixture
async def seeded(store: PostgresLivenessStore) -> dict[str, object]:
    """One job with three listings: a Greenhouse feed and two aggregators.

    The shape the rollup's headline claim is about — one authoritative source
    and several that only echo it. The hazards are the measured ones: a
    Greenhouse posting outlives an Unstop posting by two orders of magnitude.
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
