"""The fit that retires §10's warning.

`λ` is linear in every stale-impression figure the design quotes and it sets
`k` through the budget solve, so these numbers decide the schedule. Every
assertion here is checkable by hand, which is the point of keeping the
arithmetic out of SQL.
"""

from __future__ import annotations

import math

import pytest

from liveness.metrics.hazard import MIN_CLOSURES_TO_TRUST, fit, render


def test_the_estimate_is_occurrences_over_exposure() -> None:
    """20 closures over 1000 listing-days is 2%/day. The whole estimator."""
    result = fit("linkedin", closures=20, exposure_days=1000.0, seed=0.02)
    assert result.fitted == pytest.approx(0.02)
    assert result.ratio_to_seed == pytest.approx(1.0)


def test_open_listings_are_censored_not_dropped() -> None:
    """The bias this guards against, stated as two calls.

    Counting only the listings that closed — 20 closures over the 200 days
    *those twenty* were watched — gives 0.1/day, five times the truth.
    Censored exposure means every listing contributes the days it was watched
    whether or not it died.
    """
    honest = fit("linkedin", closures=20, exposure_days=1000.0, seed=0.02)
    if_we_dropped_the_survivors = fit("linkedin", closures=20, exposure_days=200.0, seed=0.02)
    assert honest.fitted == pytest.approx(0.02)
    assert if_we_dropped_the_survivors.fitted == pytest.approx(0.10)
    assert if_we_dropped_the_survivors.fitted > 4 * honest.fitted


def test_the_interval_is_multiplicative_around_the_estimate() -> None:
    """A rate cannot go negative, so the interval is symmetric on the log
    scale: `λ̂ · exp(±1.96/√d)`."""
    result = fit("linkedin", closures=25, exposure_days=500.0, seed=0.02)
    spread = math.exp(1.959963984540054 / 5.0)
    assert result.fitted == pytest.approx(0.05)
    assert result.ci_low == pytest.approx(0.05 / spread)
    assert result.ci_high == pytest.approx(0.05 * spread)
    assert result.ci_low < result.fitted < result.ci_high


def test_the_interval_narrows_as_evidence_accumulates() -> None:
    """Same rate, more events. This is why `MIN_CLOSURES_TO_TRUST` is a count
    and not a share."""

    def width(d: int) -> float:
        f = fit("s", closures=d, exposure_days=d / 0.02, seed=0.02)
        assert f.ci_high is not None and f.ci_low is not None
        return f.ci_high / f.ci_low

    assert width(10) > width(100) > width(1000)
    assert width(1000) < 1.2


# --------------------------------------------------------------- the guard


def test_too_few_closures_keeps_the_seed() -> None:
    """Below the threshold the estimate is noise, and noise written into
    `source_policy` would reshape the whole schedule."""
    result = fit("lever", closures=3, exposure_days=400.0, seed=0.02)
    assert result.fitted == pytest.approx(0.0075)
    assert result.trustworthy is False
    assert result.recommended == 0.02


def test_an_untrustworthy_fit_is_never_blended_with_the_seed() -> None:
    """A blend produces a number that is neither measured nor declared, and
    §0 says every figure in this system must have legible provenance."""
    result = fit("lever", closures=1, exposure_days=100.0, seed=0.02)
    assert result.recommended in (0.02,)
    assert result.recommended != pytest.approx((0.01 + 0.02) / 2)


def test_zero_closures_offers_no_interval() -> None:
    """A point estimate of 0 is certainly wrong. Dressing it up with an
    interval would make it look like a finding."""
    result = fit("greenhouse", closures=0, exposure_days=5_000.0, seed=0.01)
    assert result.fitted == 0.0
    assert (result.ci_low, result.ci_high) == (None, None)
    assert result.trustworthy is False
    assert result.recommended == 0.01


def test_no_exposure_at_all_is_not_a_division_by_zero() -> None:
    """A source that has never been probed. Common on the day one is added."""
    result = fit("ashby", closures=0, exposure_days=0.0, seed=0.01)
    assert result.fitted is None
    assert result.ratio_to_seed is None
    assert result.recommended == 0.01


@pytest.mark.parametrize(("closures", "exposure"), [(-1, 10.0), (5, -1.0)])
def test_impossible_counts_are_refused(closures, exposure) -> None:
    with pytest.raises(ValueError):
        fit("x", closures=closures, exposure_days=exposure, seed=0.02)


# --------------------------------------------------------------- the verdict


def test_a_fit_that_agrees_with_the_seed_says_so() -> None:
    """Worth separating from "not enough data": plenty of events and the same
    answer is a result, not a failure."""
    result = fit("linkedin", closures=400, exposure_days=20_000.0, seed=0.02)
    assert result.trustworthy is True
    assert result.seed_is_inside_the_interval is True


def test_a_fit_that_contradicts_the_seed_says_that_instead() -> None:
    """The case §10's warning is about. A seed of 2%/day against a measured
    6%/day means the schedule has been solved for a third of the real risk —
    every TTL too long, every stale-impression figure understated by 3x."""
    result = fit("naukri", closures=600, exposure_days=10_000.0, seed=0.02)
    assert result.fitted == pytest.approx(0.06)
    assert result.ratio_to_seed == pytest.approx(3.0)
    assert result.trustworthy is True
    assert result.seed_is_inside_the_interval is False
    assert result.recommended == pytest.approx(0.06)


def test_the_threshold_is_where_the_estimate_starts_beating_the_seed() -> None:
    at = fit("s", closures=MIN_CLOSURES_TO_TRUST, exposure_days=500.0, seed=0.02)
    below = fit("s", closures=MIN_CLOSURES_TO_TRUST - 1, exposure_days=500.0, seed=0.02)
    assert at.trustworthy is True
    assert below.trustworthy is False


# --------------------------------------------------------------- the report


def test_the_table_names_why_a_row_is_being_withheld() -> None:
    """A source with too little data is information about the sweep, not an
    absence of information — so it gets a row, with the reason."""
    lines = render(
        [
            fit("linkedin", closures=600, exposure_days=10_000.0, seed=0.02),
            fit("lever", closures=2, exposure_days=900.0, seed=0.01),
            fit("ashby", closures=0, exposure_days=0.0, seed=0.01),
        ]
    )
    text = "\n".join(lines)
    assert "USE FIT" in text
    assert "keep seed (2 < 10 closures)" in text
    assert "ashby" in text
    assert "left truncation" in text


def test_the_table_states_what_the_exposure_window_excludes() -> None:
    """Exposure starts at first observation, not at posting. Days nobody
    watched are not days of evidence, and a reader comparing this against a
    job-board's own numbers needs to know that."""
    assert any("first observation" in line for line in render([]))
