"""The sqrt-rule, checked as a derivation rather than as a remembered number."""

from __future__ import annotations

import math
import random
from datetime import UTC, datetime, timedelta

import pytest

from liveness.scheduler.policy import (
    BudgetInfeasible,
    backoff_ttl_s,
    exact_stale_fraction,
    expected_stale_fraction,
    next_check_at,
    priority,
    schedule_ttls,
    solve_k,
    spend_rps,
    ttl_seconds,
)

MIN_TTL = 900.0
MAX_TTL = 14 * 86_400.0
LAM = 0.02
WIDE = {"min_ttl_s": 1.0, "max_ttl_s": 1e12}  # clamps out of the way


def zipf(n: int = 2_000, total: float = 1_000_000.0, s: float = 1.0) -> list[float]:
    weights = [1.0 / (r**s) for r in range(1, n + 1)]
    h = sum(weights)
    return [total * w / h for w in weights]


# --------------------------------------------------------------- the shape


def test_the_interval_scales_with_the_inverse_square_root() -> None:
    """Not flat, not linear. A job with 100x the impressions is rechecked 10x
    as often — which is the entire content of §7.2."""
    a = ttl_seconds(100.0, k=1_000.0, **WIDE)
    b = ttl_seconds(10_000.0, k=1_000.0, **WIDE)
    assert a / b == pytest.approx(10.0)


def test_a_more_popular_job_is_never_rechecked_less_often() -> None:
    ttls = [ttl_seconds(i, k=50_000.0, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL) for i in zipf()]
    assert ttls == sorted(ttls)


def test_a_job_nobody_has_seen_is_treated_as_one_impression() -> None:
    """Total rather than guarded: zero expected harm and `1 / sqrt(0)` are
    different problems, and the clamp sends both to the same place anyway."""
    assert ttl_seconds(0.0, k=1_000.0, **WIDE) == ttl_seconds(1.0, k=1_000.0, **WIDE)


def test_the_hazard_rate_does_not_change_the_allocation() -> None:
    """`lambda` falls out of the first-order condition, so it scales the loss
    without reshaping the schedule.

    Worth a test because `lambda_per_day` is the system's least defensible
    number (open item #1), and this is the proof that being wrong about it
    cannot distort the thing it looks most likely to distort.
    """
    imp = zipf()
    ttls = schedule_ttls(imp, budget_rps=0.5, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)
    flat = [len(imp) / 0.5] * len(imp)
    ratios = {
        round(
            expected_stale_fraction(imp, flat, lambda_per_day=lam)
            / expected_stale_fraction(imp, ttls, lambda_per_day=lam),
            9,
        )
        for lam in (0.002, 0.02, 0.2, 0.9)
    }
    assert len(ratios) == 1


# --------------------------------------------------------------- the budget solve


def test_the_solved_schedule_spends_exactly_its_budget() -> None:
    imp = zipf()
    for budget in (0.05, 0.2315, 0.93, 2.0):
        ttls = schedule_ttls(imp, budget_rps=budget, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)
        assert spend_rps(ttls) == pytest.approx(budget, rel=1e-6)


def test_the_budget_is_met_even_when_the_floor_binds() -> None:
    """The case the naive implementation gets wrong, stated separately because
    it is the only case where it differs."""
    imp = zipf()
    ttls = schedule_ttls(imp, budget_rps=2.0, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)
    assert sum(1 for t in ttls if t <= MIN_TTL) > 0
    assert spend_rps(ttls) == pytest.approx(2.0, rel=1e-6)


def test_clamping_after_scaling_breaks_the_budget() -> None:
    """The bug the build plan names, written down so it stays fixed.

    Solving for `k` with no clamps and clamping the answer afterwards pushes
    the hottest jobs' intervals *up* to the floor, which spends less than the
    budget allows. Every "at equal budget" comparison downstream then compares
    two different budgets, silently and in the flattering direction.
    """
    imp = zipf()
    budget = 2.0

    naive_k = solve_k(imp, budget_rps=budget, **WIDE)
    naive = [min(max(naive_k / math.sqrt(i), MIN_TTL), MAX_TTL) for i in imp]

    correct = schedule_ttls(imp, budget_rps=budget, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)

    assert spend_rps(naive) < budget * 0.99, "the naive version should underspend"
    assert spend_rps(correct) == pytest.approx(budget, rel=1e-6)
    # and underspending is not free: it loses more
    naive_loss = expected_stale_fraction(imp, naive, lambda_per_day=LAM)
    correct_loss = expected_stale_fraction(imp, correct, lambda_per_day=LAM)
    assert correct_loss < naive_loss


def test_a_budget_the_floor_cannot_absorb_is_refused() -> None:
    with pytest.raises(BudgetInfeasible, match="cannot be spent"):
        solve_k([1.0] * 100, budget_rps=100 / MIN_TTL * 1.5, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)


def test_a_budget_below_the_ceiling_s_cost_is_refused() -> None:
    """Silence here would mean quietly exceeding a per-source quota, which is
    the one failure §7.1 says gets us blocked."""
    with pytest.raises(BudgetInfeasible, match="will be exceeded"):
        solve_k([1.0] * 100, budget_rps=100 / MAX_TTL * 0.5, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)


# --------------------------------------------------------------- optimality


def test_the_solution_beats_a_flat_ttl_at_the_same_budget() -> None:
    imp = zipf()
    budget = 0.2315
    flat = [len(imp) / budget] * len(imp)
    ttls = schedule_ttls(imp, budget_rps=budget, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)
    assert spend_rps(flat) == pytest.approx(spend_rps(ttls), rel=1e-6)
    assert expected_stale_fraction(imp, ttls, lambda_per_day=LAM) < expected_stale_fraction(
        imp, flat, lambda_per_day=LAM
    )


def test_no_budget_preserving_reallocation_does_better() -> None:
    """Optimality, checked rather than cited.

    The derivation says this schedule is the minimum. A derivation can have an
    algebra slip in it, so: take the solution, move budget between two jobs in
    every direction the clamps allow, and confirm the loss always goes up. 300
    random perturbations, none of which finds anything.
    """
    imp = zipf(n=400)
    ttls = schedule_ttls(imp, budget_rps=0.2, **WIDE)
    base = expected_stale_fraction(imp, ttls, lambda_per_day=LAM)

    rng = random.Random(20260219)
    for _ in range(300):
        a, b = rng.sample(range(len(imp)), 2)
        shift = rng.uniform(0.001, 0.2) * (1.0 / ttls[a])
        moved = list(ttls)
        moved[a] = 1.0 / (1.0 / ttls[a] - shift)  # check a less often
        moved[b] = 1.0 / (1.0 / ttls[b] + shift)  # spend it on b
        assert spend_rps(moved) == pytest.approx(spend_rps(ttls), rel=1e-9)
        assert expected_stale_fraction(imp, moved, lambda_per_day=LAM) >= base


# --------------------------------------------------------------- the objective


def test_a_once_a_day_sweep_loses_half_the_daily_hazard() -> None:
    """The sanity anchor for every percentage this system quotes: check
    everything once a day at 2%/day and 1.00% of impressions are stale."""
    imp = zipf()
    daily = [86_400.0] * len(imp)
    assert expected_stale_fraction(imp, daily, lambda_per_day=0.02) == pytest.approx(0.01)


def test_the_linearised_objective_is_close_enough_to_the_truth() -> None:
    """`lambda*T/2` is what makes the Lagrangian solvable, and it over-states
    the loss. Measured rather than waved away: under 1% at the operating
    point, about 9% on a job parked at the 14-day ceiling — and in the
    pessimistic direction both times."""
    imp = zipf()
    ttls = schedule_ttls(imp, budget_rps=0.93, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)
    linear = expected_stale_fraction(imp, ttls, lambda_per_day=LAM)
    exact = exact_stale_fraction(imp, ttls, lambda_per_day=LAM)
    assert exact < linear
    assert linear / exact - 1 < 0.01

    ceiling_linear = expected_stale_fraction([1.0], [MAX_TTL], lambda_per_day=LAM)
    ceiling_exact = exact_stale_fraction([1.0], [MAX_TTL], lambda_per_day=LAM)
    assert 0.08 < ceiling_linear / ceiling_exact - 1 < 0.11


# --------------------------------------------------------------- ordering


def test_priority_is_impressions_times_the_chance_of_having_closed() -> None:
    assert priority(1_000.0, seconds_since_check=0.0, lambda_per_day=LAM) == 0.0
    week = priority(1_000.0, seconds_since_check=7 * 86_400, lambda_per_day=LAM)
    assert week == pytest.approx(1_000.0 * (1 - math.exp(-0.14)))


def test_a_long_unchecked_mid_rank_job_outranks_a_just_checked_hot_one() -> None:
    """Why the ordering is not simply "most popular first": popularity sets the
    interval, elapsed time breaks the ties."""
    hot_fresh = priority(95_413.0, seconds_since_check=3_600, lambda_per_day=LAM)
    mid_stale = priority(954.0, seconds_since_check=7 * 86_400, lambda_per_day=LAM)
    assert mid_stale > hot_fresh


def test_priority_uses_the_exact_form_not_the_linear_one() -> None:
    """There is no closed form to protect here, only an ordering — so exactness
    is free, and the jobs it has to rank are exactly the long-unchecked ones
    where the two forms disagree."""
    long_gap = 60 * 86_400.0
    linear = 1.0 * LAM * long_gap / 86_400
    assert priority(1.0, seconds_since_check=long_gap, lambda_per_day=LAM) < linear * 0.8


# --------------------------------------------------------------- plumbing


def test_next_check_at_adds_the_interval_to_the_caller_s_clock() -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    when = next_check_at(
        now=now, impressions=10_000.0, k=500_000.0, min_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL
    )
    assert when == now + timedelta(seconds=5_000.0)


def test_a_naive_datetime_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        next_check_at(
            now=datetime(2026, 12, 8, 12, 0),
            impressions=1.0,
            k=1.0,
            min_ttl_s=MIN_TTL,
            max_ttl_s=MAX_TTL,
        )


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"min_ttl_s": 0, "max_ttl_s": 10}, "min_ttl_s must be positive"),
        ({"min_ttl_s": 10, "max_ttl_s": 10}, "must be <"),
    ],
)
def test_an_impossible_ttl_window_is_refused(kwargs: dict, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        ttl_seconds(1.0, k=1.0, **kwargs)


def test_an_impossible_hazard_is_refused() -> None:
    with pytest.raises(ValueError, match="lambda_per_day"):
        expected_stale_fraction([1.0], [1.0], lambda_per_day=0.0)
    with pytest.raises(ValueError, match="lambda_per_day"):
        priority(1.0, seconds_since_check=1.0, lambda_per_day=1.0)


# --------------------------------------------------------------- backoff


def test_backoff_doubles_from_the_floor() -> None:
    """Added in Part 6, but it belongs here: it answers the same question as
    `ttl_seconds` — when to look again — from different evidence."""
    intervals = [backoff_ttl_s(n, base_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL) for n in range(1, 6)]
    assert intervals == [900.0, 1_800.0, 3_600.0, 7_200.0, 14_400.0]


def test_backoff_stops_at_the_ceiling_rather_than_growing_without_bound() -> None:
    """A source down for a month must still be retried eventually; `2**n`
    without a cap reaches the heat death of the universe by failure 60."""
    assert backoff_ttl_s(60, base_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL) == MAX_TTL


def test_jitter_spreads_retries_over_the_upper_half_of_the_interval() -> None:
    """Enough spread to break synchronisation, not so much that a listing is
    retried almost immediately after a failure."""
    spread = [
        backoff_ttl_s(3, base_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL, jitter=j / 10) for j in range(10)
    ]
    assert max(spread) == 3_600.0
    assert min(spread) == pytest.approx(1_980.0)
    assert all(1_800.0 <= value <= 3_600.0 for value in spread)


def test_backoff_refuses_to_be_called_for_a_success() -> None:
    """`consecutive_fail` is zero on a listing that answered, and a caller
    passing it here has confused the two rules. Silence would mean a healthy
    popular job quietly moved onto the failure schedule."""
    with pytest.raises(ValueError, match="backoff is for failures"):
        backoff_ttl_s(0, base_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL)


@pytest.mark.parametrize("bad", [1.0, 1.5, -0.1])
def test_an_out_of_range_jitter_is_refused(bad: float) -> None:
    with pytest.raises(ValueError, match="jitter"):
        backoff_ttl_s(1, base_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL, jitter=bad)


def test_a_factor_that_does_not_grow_is_refused() -> None:
    with pytest.raises(ValueError, match="factor"):
        backoff_ttl_s(3, base_ttl_s=MIN_TTL, max_ttl_s=MAX_TTL, factor=1.0)
