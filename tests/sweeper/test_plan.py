"""Planning a source: its own quota, its own clamps, its own allocation."""

from __future__ import annotations

import logging

import pytest
from tests.sweeper.conftest import RecordingStore, policy

from liveness.scheduler.policy import spend_rps, ttl_seconds
from liveness.sweeper.plan import plan_source


async def test_the_bucket_is_the_source_s_own_rate_limit() -> None:
    """Quota is per source because the constraint is per source: 56% of apply
    URLs sit on one host, and that host's limit says nothing about any
    other's."""
    store = RecordingStore(impressions={"linkedin": [10.0] * 100})
    plan = await plan_source(store, policy("linkedin", rps_limit=0.2))
    assert plan.bucket.rate_per_s == pytest.approx(0.2)


async def test_a_source_with_nothing_live_needs_no_allocation() -> None:
    """`solve_k` has no distribution to work with, and refusing to plan would
    mean a newly-added source could never be swept into existence."""
    store = RecordingStore(impressions={"linkedin": []})
    plan = await plan_source(store, policy())
    assert plan.population == 0
    assert plan.k == 900.0


async def test_the_allocation_uses_this_source_s_clamps_not_a_global_pair() -> None:
    """§4.4: a Greenhouse posting outlives an Unstop posting by two orders of
    magnitude, so they do not share a ceiling. The 14-day ceiling that is
    right for LinkedIn would mean an Unstop listing — median age at delivery
    0.4 days — is checked once in its entire life."""
    impressions = [float(1_000 // r) for r in range(1, 501)]
    store = RecordingStore(impressions={"unstop": impressions, "linkedin": impressions})
    coldest = impressions[-1]

    unstop = await plan_source(store, policy("unstop", max_ttl_s=86_400, rps_limit=0.01))
    linkedin = await plan_source(store, policy("linkedin", max_ttl_s=1_209_600, rps_limit=0.01))

    unstop_tail = ttl_seconds(coldest, k=unstop.k, min_ttl_s=900, max_ttl_s=86_400)
    linkedin_tail = ttl_seconds(coldest, k=linkedin.k, min_ttl_s=900, max_ttl_s=1_209_600)

    assert unstop_tail == 86_400  # pinned to its own ceiling
    assert linkedin_tail > 86_400  # free to go colder


async def test_the_planned_schedule_spends_the_source_s_budget() -> None:
    impressions = [float(10_000 // r) for r in range(1, 5_001)]
    pol = policy("linkedin", rps_limit=0.5)
    store = RecordingStore(impressions={"linkedin": impressions})

    plan = await plan_source(store, pol)
    ttls = [
        ttl_seconds(i, k=plan.k, min_ttl_s=pol.min_ttl_s, max_ttl_s=pol.max_ttl_s)
        for i in impressions
    ]
    assert spend_rps(ttls) == pytest.approx(0.5, rel=1e-4)


# --------------------------------------------------------------- the clamps bind


async def test_a_small_source_cannot_spend_its_whole_allowance() -> None:
    """Forty listings and a 1 req/s allowance: at the 15-minute floor that is
    0.044 req/s and there is nothing else to buy. Probing faster than the
    floor is not more information, it is the same page again.

    `solve_k` refuses this as a *configuration* — rightly, because it means
    quota was bought that cannot be used — but here it is routine, so the
    budget is clamped and the plan still comes out.
    """
    store = RecordingStore(impressions={"linkedin": [5.0] * 40})
    pol = policy("linkedin", rps_limit=1.0)

    plan = await plan_source(store, pol)

    ttls = [ttl_seconds(5.0, k=plan.k, min_ttl_s=900, max_ttl_s=pol.max_ttl_s)] * 40
    assert spend_rps(ttls) == pytest.approx(40 / 900, rel=1e-3)
    assert plan.bucket.rate_per_s == 1.0  # the allowance is untouched, just unspent


async def test_a_source_too_large_for_its_quota_says_so_out_loud(caplog) -> None:
    """The opposite end, and the one that matters operationally: half a
    million listings against a tiny allowance means even the 14-day ceiling
    costs more than the quota. The plan still comes out — the bucket enforces
    the real limit and the backlog simply grows — but it is a warning, because
    silence here is a source being probed faster than it has agreed to.
    """
    store = RecordingStore(impressions={"linkedin": [1.0] * 500_000})
    pol = policy("linkedin", rps_limit=0.01, max_ttl_s=1_209_600)

    with caplog.at_level(logging.WARNING, logger="liveness.sweeper.plan"):
        plan = await plan_source(store, pol)

    assert "over-probed" in caplog.text
    assert plan.population == 500_000
    assert plan.bucket.rate_per_s == 0.01


async def test_planning_reads_popularity_once_not_once_per_listing() -> None:
    """The cadence argument for `plan_source` existing at all: per batch this
    would be a table scan per batch, which is the cost §7.3 exists to avoid."""
    store = RecordingStore(impressions={"linkedin": [10.0] * 1_000})
    await plan_source(store, policy())
    assert store.impressions_calls == ["linkedin"]
