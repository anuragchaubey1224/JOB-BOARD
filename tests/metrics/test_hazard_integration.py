"""The exposure query behind the fit, against real Postgres.

The arithmetic is unit-tested; what needs a database is the definition of
exposure — which listings count, from when, and which are dropped.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import Job, Listing, Verdict
from liveness.metrics.hazard import fit

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


async def seed_source(store, source: str) -> None:
    await store.upsert_source_policy(
        source,
        source_class=SourceClass.HARD,
        rps_limit=1.0,
        daily_limit=1_000,
        lambda_per_day=0.02,
        min_ttl_s=900,
        max_ttl_s=86_400,
    )


async def listing(store, n: int, *, source: str = "linkedin") -> str:
    stable_job_id = f"{source}:{n}"
    await store.upsert_job(
        Job(
            job_key=f"jobkey{n:010d}",
            title_norm=f"role {n}",
            company_key="acme",
            location_norm="remote",
            first_seen_at=NOW - timedelta(days=30),
        )
    )
    await store.upsert_listing(
        Listing(
            stable_job_id=stable_job_id,
            job_key=f"jobkey{n:010d}",
            source=source,
            source_class=SourceClass.HARD,
            apply_url=f"https://example.invalid/{n}",
        ),
        next_check_at=NOW,
    )
    return stable_job_id


async def observe(store, stable_job_id: str, state: Liveness, at: datetime) -> None:
    await store.apply_verdict(
        stable_job_id,
        Verdict(
            state=state,
            kind=ProbeKind.HTTP_OK if state is Liveness.OPEN else ProbeKind.HTTP_GONE,
            confidence=1.0,
            observed_at=at,
        ),
        next_check_at=at + timedelta(hours=1),
        now=at,
    )


async def test_a_listing_that_closed_contributes_an_event_and_its_exposure(
    store,
) -> None:
    await seed_source(store, "linkedin")
    one = await listing(store, 1)
    await observe(store, one, Liveness.OPEN, NOW - timedelta(days=10))
    await observe(store, one, Liveness.CLOSED, NOW - timedelta(days=6))

    closures, days = (await store.hazard_exposure())["linkedin"]
    assert closures == 1
    assert days == pytest.approx(4.0, abs=0.01)


async def test_a_listing_still_open_contributes_exposure_and_no_event(store) -> None:
    """Censoring, in the database. This is the row that keeps the estimate
    honest — drop it and the hazard is computed only over listings that
    died."""
    await seed_source(store, "linkedin")
    one = await listing(store, 1)
    await observe(store, one, Liveness.OPEN, NOW - timedelta(days=10))
    await observe(store, one, Liveness.OPEN, NOW - timedelta(days=2))

    closures, days = (await store.hazard_exposure())["linkedin"]
    assert closures == 0
    assert days == pytest.approx(8.0, abs=0.01)


async def test_a_listing_already_closed_when_we_first_looked_is_dropped(store) -> None:
    """**Left truncation, and the reason it must not be counted.**

    We never watched this listing while it was open, so its closure is an
    artefact of when we started looking rather than a transition we observed.
    Counting it adds to the numerator with no matching exposure in the
    denominator, which is how a hazard estimate runs away.
    """
    await seed_source(store, "linkedin")
    never_open = await listing(store, 1)
    await observe(store, never_open, Liveness.CLOSED, NOW - timedelta(days=5))

    assert await store.hazard_exposure() == {}


async def test_the_two_kinds_of_listing_combine_into_one_rate(store) -> None:
    """Two closures over twenty listing-days is 0.1/day — the estimator is
    occurrence over exposure, and the exposure is everybody's."""
    await seed_source(store, "linkedin")
    for n in (1, 2):
        one = await listing(store, n)
        await observe(store, one, Liveness.OPEN, NOW - timedelta(days=10))
        await observe(store, one, Liveness.CLOSED, NOW - timedelta(days=5))
    for n in (3, 4):
        one = await listing(store, n)
        await observe(store, one, Liveness.OPEN, NOW - timedelta(days=10))
        await observe(store, one, Liveness.OPEN, NOW - timedelta(days=5))

    closures, days = (await store.hazard_exposure())["linkedin"]
    assert (closures, round(days)) == (2, 20)
    assert fit("linkedin", closures=closures, exposure_days=days, seed=0.02).fitted == (
        pytest.approx(0.1)
    )


async def test_exposure_is_reported_per_source(store) -> None:
    """`λ` is per source because sources differ by 100x in how long a posting
    survives. One global number would schedule both wrongly."""
    await seed_source(store, "linkedin")
    await seed_source(store, "greenhouse")
    fast = await listing(store, 1, source="linkedin")
    slow = await listing(store, 2, source="greenhouse")
    await observe(store, fast, Liveness.OPEN, NOW - timedelta(days=4))
    await observe(store, fast, Liveness.CLOSED, NOW - timedelta(days=2))
    await observe(store, slow, Liveness.OPEN, NOW - timedelta(days=40))
    await observe(store, slow, Liveness.OPEN, NOW - timedelta(days=1))

    exposure = await store.hazard_exposure()
    assert exposure["linkedin"][0] == 1
    assert exposure["greenhouse"][0] == 0
    assert exposure["greenhouse"][1] > exposure["linkedin"][1]


async def test_a_source_nobody_has_probed_is_absent_rather_than_zero(store) -> None:
    """Absent and zero mean different things. A source with no probes has not
    been measured; a source with zero closures has."""
    await seed_source(store, "ashby")
    await listing(store, 1, source="ashby")

    assert "ashby" not in await store.hazard_exposure()
