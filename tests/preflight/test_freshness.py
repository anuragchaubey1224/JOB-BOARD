"""§5.6's rule. Pure, so the whole of it is a truth table."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.doubles import NOW

from liveness.domain.enums import Liveness, SourceClass
from liveness.preflight.freshness import DEFAULT_BUDGET, Reason, should_probe


def rule(
    state: Liveness = Liveness.OPEN,
    *,
    source_class: SourceClass = SourceClass.HARD,
    age_s: float | None = 60,
    budget=None,
):
    checked = None if age_s is None else NOW - timedelta(seconds=age_s)
    return should_probe(
        state=state,
        source_class=source_class,
        last_checked_at=checked,
        now=NOW,
        budget=budget,
    )


# --------------------------------------------------------------- the table


def test_a_closed_listing_is_never_probed() -> None:
    """Terminal: a probe could only spend a request to confirm it.

    In practice this barely arrives — the gate removed the job from the deck
    before anyone could click. It is handled because "barely" is not "never",
    and a stale deck held open in a browser tab is exactly the path that
    reaches it.
    """
    ruling = rule(Liveness.CLOSED, age_s=10_000_000)
    assert ruling.probe is False
    assert ruling.reason is Reason.CLOSED


def test_an_uncertain_listing_is_always_probed_however_fresh() -> None:
    """The one case where the system genuinely does not know, at the moment a
    user is about to spend a tailoring session on it. `F` does not apply: a
    freshness budget is a statement about how fast a known answer decays, and
    there is no known answer here."""
    ruling = rule(Liveness.UNCERTAIN, age_s=0)
    assert ruling.probe is True
    assert ruling.reason is Reason.UNCERTAIN


def test_a_fresh_open_listing_is_trusted() -> None:
    ruling = rule(Liveness.OPEN, age_s=600)  # tier C budget is 900s
    assert ruling.probe is False
    assert ruling.reason is Reason.FRESH


def test_a_stale_open_listing_is_probed() -> None:
    ruling = rule(Liveness.OPEN, age_s=1_200)
    assert ruling.probe is True
    assert ruling.reason is Reason.STALE


def test_an_open_listing_with_no_check_behind_it_is_probed() -> None:
    """A guard rather than a live path, and worth being explicit about.

    Ingestion writes UNCERTAIN, not OPEN — a source handing us a listing again
    is not a statement that the job is open — so a never-checked listing is
    caught by the UNCERTAIN rule first. This covers an OPEN row with a NULL
    check, which the schema permits and a backfill or a manual UPDATE can
    produce. The alternative is reading the clock against `None`, which is a
    crash on the Apply path.
    """
    ruling = rule(Liveness.OPEN, age_s=None)
    assert ruling.probe is True
    assert ruling.reason is Reason.NEVER_CHECKED


def test_the_boundary_is_inclusive_so_f_means_at_most_f() -> None:
    assert rule(age_s=900).probe is False
    assert rule(age_s=900.001).probe is True


# --------------------------------------------------------------- per tier


def test_a_feed_backed_listing_is_not_probed_at_all() -> None:
    """Tier A is exempt because the feed sweep already maintains an
    authoritative local mirror — a direct fetch would be a *worse* answer
    bought with a request."""
    ruling = rule(source_class=SourceClass.AUTHORITATIVE, age_s=10_000_000)
    assert ruling.probe is False
    assert ruling.reason is Reason.FEED_MIRROR


def test_uncertainty_overrides_the_feed_exemption() -> None:
    """**The one rule-ordering decision in this file.**

    §5.6 says Tier A is never probed, and separately that UNCERTAIN is always
    probed. They collide on a Tier-A listing whose feed read failed, and
    UNCERTAIN wins: the exemption exists because the feed is a *better* answer
    than a direct fetch, and a failed feed read is not an answer at all.
    """
    ruling = rule(Liveness.UNCERTAIN, source_class=SourceClass.AUTHORITATIVE, age_s=0)
    assert ruling.probe is True
    assert ruling.reason is Reason.UNCERTAIN


def test_the_scarcest_quota_gets_the_longest_budget() -> None:
    """Tier C is the rate-limited majority — 56% of apply URLs on one host —
    so it is where `F` buys the most and where it is set longest."""
    assert DEFAULT_BUDGET[SourceClass.AUTHORITATIVE] is None
    assert DEFAULT_BUDGET[SourceClass.SCRAPEABLE] == 300
    assert DEFAULT_BUDGET[SourceClass.HARD] == 900


def test_an_unrecognised_source_class_gets_the_conservative_budget() -> None:
    """Not a crash and not "probe always": an unknown source is most likely a
    scraped one, and the budget that protects a scarce quota is the right
    default when you do not know whose quota it is."""
    ruling = should_probe(
        state=Liveness.OPEN,
        source_class=SourceClass.UNKNOWN,
        last_checked_at=NOW - timedelta(seconds=600),
        now=NOW,
        budget={SourceClass.HARD: 900},
    )
    assert ruling.probe is False


# --------------------------------------------------------------- the measurement


def test_a_longer_budget_buys_fewer_probes_with_diminishing_returns() -> None:
    """§5.6's second table, as a shape rather than as numbers.

    The absolute rates there — 1.00x, 1.18x, 1.82x, 2.38x — come from real
    click ages, and asserting them against a made-up distribution would only
    be testing the distribution I made up. What *is* worth pinning is the
    property those numbers were read for: each step up saves less than the
    one before, which is the whole argument for stopping at 15 minutes rather
    than going to 30 and buying another 0.01% of staleness for very little.
    """
    ages = [2**i for i in range(1, 15)] * 10

    def probe_rate(budget_s: int) -> float:
        probes = sum(
            1
            for age in ages
            if should_probe(
                state=Liveness.OPEN,
                source_class=SourceClass.HARD,
                last_checked_at=NOW - timedelta(seconds=age),
                now=NOW,
                budget={SourceClass.HARD: budget_s},
            ).probe
        )
        return probes / len(ages)

    rates = [probe_rate(f) for f in (0, 300, 900, 1_800)]

    assert rates[0] == 1.0  # F = 0 is "always probe", by construction
    assert rates == sorted(rates, reverse=True)
    first_step = rates[0] - rates[1]
    last_step = rates[2] - rates[3]
    assert first_step > 5 * last_step


# --------------------------------------------------------------- the unplanned consequence


def test_the_budget_skips_exactly_the_jobs_that_generate_its_load() -> None:
    """§5.6's third table, recomputed from Part 5's actual schedule.

    This is the claim that makes `F` nearly free, and it is not a design — it
    is a **consequence** of the sqrt-rule that nobody arranged. Popular jobs
    get short recheck intervals because they are popular; popular jobs get
    clicked because they are popular. So the sweeper happens to keep fresh
    precisely the jobs preflight is asked about most.

    A click lands at a uniform point in the listing's recheck interval, so the
    chance of finding it inside the budget is `min(F/T, 1)`:

        rank      clicks/day   sweeper TTL   P(fresh at 15 min)
           1         4,770          15 min        100%
          10           477          16 min         95%
         100            48          50 min         30%
      20,000           0.2        11.8 h            2%

    Nothing in Part 7 was tuned to produce that. If the sqrt-rule were ever
    replaced by a flat TTL, the budget would stop paying — which is why this
    test reaches into the scheduler instead of asserting four constants.
    """
    from liveness.scheduler.policy import schedule_ttls
    from liveness.sim.workload import zipf_impressions

    impressions = zipf_impressions(20_000, 1_000_000.0, 1.0)
    ttls = schedule_ttls(impressions, budget_rps=0.93, min_ttl_s=900, max_ttl_s=14 * 86_400)
    budget_s = 900.0

    def chance_fresh(rank: int) -> float:
        return min(budget_s / ttls[rank - 1], 1.0)

    assert chance_fresh(1) == 1.0
    assert chance_fresh(10) == pytest.approx(0.95, abs=0.02)
    assert chance_fresh(100) == pytest.approx(0.30, abs=0.02)
    assert chance_fresh(20_000) == pytest.approx(0.02, abs=0.01)

    # And the headline: click-weighted, 15 minutes removes 45% of the probes.
    total = sum(impressions)
    probe_rate = (
        sum(
            imp * (1.0 - min(budget_s / ttl, 1.0))
            for imp, ttl in zip(impressions, ttls, strict=True)
        )
        / total
    )
    assert probe_rate == pytest.approx(0.5489, abs=0.001)  # §5.6: 27,446 / 50,000
    assert 1 / probe_rate == pytest.approx(1.82, abs=0.01)
