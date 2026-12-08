"""Tier C: free, useful for ordering, and never allowed to decide."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind
from liveness.probes.prior import prior_verdict, staleness_risk, survival_probability

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
LAMBDA = 0.02  # ASSUMED — open item #1


def test_the_prior_never_closes_a_job() -> None:
    """The whole point of the tier.

    A job removed because a model thought it was probably gone has been
    removed for a reason that traces to no observation, and P7 says every
    verdict carries its provenance. There is none here — only an exponent.
    """
    ancient = prior_verdict(first_seen_at=NOW - timedelta(days=3650), lambda_per_day=LAMBDA)

    assert ancient.state is Liveness.UNCERTAIN
    assert ancient.kind is ProbeKind.SURVIVAL_PRIOR
    assert ancient.confidence < 0.001  # all but certainly closed, and still not CLOSED


def test_the_domain_enforces_the_same_rule_independently() -> None:
    """Belt and braces on purpose: the invariant is worth more than the line of
    code it costs twice."""
    assert not ProbeKind.SURVIVAL_PRIOR.can_prove_closure


def test_confidence_carries_the_estimate_the_state_refuses_to() -> None:
    """So the scheduler can read it. A high-confidence guess is still a guess;
    what makes it safe is that it cannot be a closure."""
    fresh = prior_verdict(first_seen_at=NOW - timedelta(days=1), lambda_per_day=LAMBDA, now=NOW)
    old = prior_verdict(first_seen_at=NOW - timedelta(days=100), lambda_per_day=LAMBDA, now=NOW)
    assert fresh.confidence > old.confidence
    assert fresh.state is old.state is Liveness.UNCERTAIN


# --------------------------------------------------------------- the arithmetic


def test_survival_decays_exponentially() -> None:
    assert survival_probability(0, LAMBDA) == 1.0
    assert survival_probability(1, LAMBDA) == pytest.approx(math.exp(-0.02))
    assert survival_probability(100, LAMBDA) == pytest.approx(math.exp(-2.0))


def test_the_median_lifetime_matches_the_configured_hazard() -> None:
    """2%/day implies a ~35-day median posting life, which is the number to
    argue about when lambda is challenged."""
    median_days = math.log(2) / LAMBDA
    assert survival_probability(median_days, LAMBDA) == pytest.approx(0.5)


def test_sources_differ_by_two_orders_of_magnitude() -> None:
    """Measured: median age at delivery ran 0.4 days on one source to 116 on
    another. A single global hazard is wrong by construction, which is why
    `source_policy.lambda_per_day` is a column."""
    after_a_week_unstop = survival_probability(7, 0.6)
    after_a_week_greenhouse = survival_probability(7, 0.004)
    assert after_a_week_unstop < 0.02
    assert after_a_week_greenhouse > 0.97


# --------------------------------------------------------------- scheduling input


def test_staleness_risk_is_about_the_last_check_not_the_posting_age() -> None:
    """This, not survival, is what ordering uses: a job checked an hour ago is
    low risk however old it is, and one checked a fortnight ago is high risk
    however new. §7.2 writes it as `impressions x (1 - exp(-lambda x age))`."""
    assert staleness_risk(1, LAMBDA) < 0.002
    assert staleness_risk(24, LAMBDA) == pytest.approx(1 - math.exp(-0.02), abs=1e-6)
    assert staleness_risk(24 * 14, LAMBDA) > 0.24


def test_risk_is_zero_the_moment_after_a_check() -> None:
    assert staleness_risk(0, LAMBDA) == 0.0


@pytest.mark.parametrize("bad", [0.0, 1.0, -0.1, 1.5])
def test_an_impossible_hazard_is_rejected(bad: float) -> None:
    with pytest.raises(ValueError, match="lambda_per_day"):
        survival_probability(1, bad)


def test_negative_time_is_rejected_rather_than_producing_over_certainty() -> None:
    """A clock skew that made a check appear to be in the future would
    otherwise yield a survival probability above 1."""
    with pytest.raises(ValueError):
        survival_probability(-1, LAMBDA)
    with pytest.raises(ValueError):
        staleness_risk(-1, LAMBDA)


def test_a_future_first_seen_is_clamped_rather_than_rejected() -> None:
    """Ingest timestamps come from sources and are sometimes ahead of us. The
    prior is an ordering hint, so refusing to produce one would cost more than
    treating the job as brand new."""
    verdict = prior_verdict(first_seen_at=NOW + timedelta(days=1), lambda_per_day=LAMBDA, now=NOW)
    assert verdict.confidence == 1.0
