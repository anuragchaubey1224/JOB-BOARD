"""`make sim` reproduces architecture.md §7.2 — including the part that failed.

Every number quoted in §7.2 is recomputed here from the configuration. If the
design document and the code ever disagree, this suite is what says so.
"""

from __future__ import annotations

import pytest

from liveness.config import load_settings
from liveness.scheduler.policy import expected_stale_fraction, spend_rps
from liveness.sim.policies import evaluate, flat, hand_tiered, sqrt_rule
from liveness.sim.study import render, run
from liveness.sim.workload import concentration, zipf_impressions

LAM = 0.02


@pytest.fixture(scope="module")
def settings():
    return load_settings()


@pytest.fixture(scope="module")
def study(settings):
    return run(settings)


# --------------------------------------------------------------- the workload


def test_impressions_sum_to_the_configured_total(settings) -> None:
    imp = zipf_impressions(settings.scale.distinct_jobs, settings.scale.user_job_pairs_per_day)
    assert sum(imp) == pytest.approx(settings.scale.user_job_pairs_per_day)


def test_the_top_half_percent_of_jobs_carry_half_the_impressions(study) -> None:
    """§7.2's premise. The sqrt-rule's entire advantage is this line, so if it
    stops being true the rule stops being worth having."""
    rows = {take: imp_share for take, _, imp_share in study.concentration}
    assert rows[100] == pytest.approx(0.495, abs=0.005)
    assert rows[1_000] == pytest.approx(0.714, abs=0.005)


def test_a_uniform_workload_would_make_the_rule_pointless() -> None:
    """Stated as a test because it is the honest limit of the claim: the gain
    is concentration, not cleverness."""
    uniform = [100.0] * 2_000
    ttls = sqrt_rule(uniform, budget_rps=0.5, min_ttl_s=900, max_ttl_s=14 * 86_400)
    assert len(set(round(t, 6) for t in ttls)) == 1
    assert expected_stale_fraction(uniform, ttls, lambda_per_day=LAM) == pytest.approx(
        expected_stale_fraction(uniform, flat(2_000, budget_rps=0.5), lambda_per_day=LAM)
    )


# --------------------------------------------------------------- §7.2's headline


def test_a_daily_sweep_of_everything_loses_exactly_one_percent(study) -> None:
    """The reference point the other numbers are read against: one sweep a day
    of 20,000 jobs at a 2%/day hazard."""
    assert study.daily_sweep.stale_fraction == pytest.approx(0.01, rel=1e-3)
    assert study.daily_sweep.spend_rps == pytest.approx(20_000 / 86_400, rel=1e-6)


def test_the_rule_is_about_two_point_six_times_better_at_every_budget(study) -> None:
    """architecture.md §7.2 claims ~2.6x. Recomputed: 2.65x, 2.63x, 2.55x."""
    gains = [p.gain for p in study.points]
    assert all(2.5 <= g <= 2.7 for g in gains), gains


def test_each_budget_row_really_is_at_equal_budget(study) -> None:
    """Without this the comparison means nothing, and the way it silently
    stops being true is clamping after scaling instead of solving through."""
    for point in study.points:
        assert point.flat.spend_rps == pytest.approx(point.budget_rps, rel=1e-6)
        assert point.sqrt.spend_rps == pytest.approx(point.budget_rps, rel=1e-6)


def test_the_operating_point_matches_the_number_in_the_config(study, settings) -> None:
    """`probe_rps = 0.93` is documented as "the point giving ~947 stale
    impressions per million". That is checkable, so it is checked."""
    assert study.operating.budget_rps == settings.budget.probe_rps
    assert study.operating.sqrt.stale_per_million == pytest.approx(947, abs=5)


def test_the_hottest_jobs_sit_on_the_floor_and_nothing_sits_on_the_ceiling(study) -> None:
    """A schedule pressed against both clamps would mean the window is wrong.
    At the operating budget only the top handful hit the 15-minute floor, and
    the coldest job is still rechecked twice a day."""
    ttls = study.operating.sqrt.ttl_s
    assert 0 < sum(1 for t in ttls if t <= study.min_ttl_s) < 20
    assert max(ttls) < study.max_ttl_s
    assert max(ttls) / 3600 == pytest.approx(11.8, abs=0.2)


# --------------------------------------------------------------- the refutation


def test_the_hand_made_tiering_is_worse_than_just_sweeping_daily(study) -> None:
    """**The test the build plan asks for.**

    "Top 200 hourly, everything else every 72h" is what everyone reaches for
    first, and it loses to the most boring policy there is: 1.341% against
    1.000%. Kept in the repo as a passing test because a design document that
    keeps its refutation is worth more than one that keeps only its answer.
    """
    assert study.tiered.stale_fraction == pytest.approx(0.01341, abs=0.0001)
    assert study.daily_sweep.stale_fraction == pytest.approx(0.01000, abs=0.0001)
    assert study.tiered.stale_fraction > study.daily_sweep.stale_fraction


def test_but_that_comparison_alone_would_be_unfair(study) -> None:
    """Said out loud, because the flattering version of the story is one line
    shorter and this project does not get to tell it.

    The hand-made policy spends 43% less than a daily sweep, so losing to it
    is not an equal-budget defeat. Given the *same* budget as a daily sweep,
    hand-tiering does beat flat.
    """
    assert study.tiered.spend_rps < study.daily_sweep.spend_rps * 0.6
    assert study.tiered.stale_fraction < study.tiered_vs_flat_same_budget.stale_fraction


def test_the_real_indictment_is_what_the_same_money_could_have_bought(study) -> None:
    """At the hand-made policy's own budget the rule loses half as much.

    So tiering is not a cheap approximation of the sqrt-rule that trades a
    little accuracy for simplicity. It is a different allocation that is
    roughly twice as expensive in the only currency that matters.
    """
    assert study.tiered_vs_sqrt_same_budget.spend_rps == pytest.approx(
        study.tiered.spend_rps, rel=1e-6
    )
    ratio = study.tiered.stale_fraction / study.tiered_vs_sqrt_same_budget.stale_fraction
    assert ratio == pytest.approx(2.0, abs=0.15)


def test_why_the_tiering_fails_is_the_tail_not_the_head(study) -> None:
    """The intuition behind hand-tiering is "the long tail barely matters".
    It is wrong: everything below rank 200 still carries 44% of impressions,
    and a 72-hour interval on 44% of impressions swamps everything the hourly
    tier saves on the other 56%."""
    total = sum(study.impressions)
    tail_share = sum(study.impressions[200:]) / total
    assert tail_share == pytest.approx(0.44, abs=0.01)

    hot_loss = expected_stale_fraction(
        study.impressions[:200], [3_600.0] * 200, lambda_per_day=LAM
    ) * (1 - tail_share)
    assert hot_loss / study.tiered.stale_fraction < 0.02  # the hot tier is ~nothing


# --------------------------------------------------------------- robustness


def test_the_rule_never_loses_to_flat_whatever_the_exponent(study) -> None:
    """`zipf_s` is ASSUMED (open item #4), so what matters is not that 1.0 is
    right but that being wrong costs some of the win rather than the win."""
    assert all(gain >= 1.0 for _, gain in study.sensitivity)
    gains = dict(study.sensitivity)
    assert gains[0.6] < gains[1.0] < gains[1.2]


def test_a_flatter_workload_still_does_no_harm() -> None:
    """The worst case for the rule is a workload with no concentration at all,
    and there it degenerates to flat rather than to something worse."""
    imp = zipf_impressions(2_000, 1_000_000.0, s=0.05)
    budget = 0.5
    ttls = sqrt_rule(imp, budget_rps=budget, min_ttl_s=900, max_ttl_s=14 * 86_400)
    assert expected_stale_fraction(imp, ttls, lambda_per_day=LAM) <= expected_stale_fraction(
        imp, flat(2_000, budget_rps=budget), lambda_per_day=LAM
    )


def test_the_linearised_objective_is_pessimistic_not_optimistic(study) -> None:
    assert study.operating.sqrt.exact_stale_fraction < study.operating.sqrt.stale_fraction


# --------------------------------------------------------------- the command


def test_the_study_is_deterministic() -> None:
    """No sampling anywhere: `make sim` is arithmetic, so two runs are the same
    run and a changed number means a changed input.

    Run on a 500-job corpus rather than the full 20,000: it is the same code
    path, and determinism is not a property that only shows up at scale. The
    full study costs about a second, which is right for a command a person
    runs and wrong for a test that runs on every save.
    """
    small = load_settings(scale={"distinct_jobs": 500}, budget={"probe_rps": 0.3})
    assert run(small, budgets=(0.05, 0.3)) == run(small, budgets=(0.05, 0.3))


def test_render_reports_the_assumptions_next_to_the_result(study, settings) -> None:
    """A cost argument that prints only its conclusion invites the reader to
    take it on trust. This one prints what it rests on first."""
    text = "\n".join(render(study, settings))
    for expected in ("ASSUMED", "open item #4", "open item #1", "zipf s", "lambda/day"):
        assert expected in text
    assert text.index("inputs") < text.index("flat vs the sqrt-rule")


def test_render_shows_all_four_rows_of_the_tiering_comparison(study, settings) -> None:
    text = "\n".join(render(study, settings))
    for name in ("hand-tiered", "daily sweep", "flat @ same budget", "sqrt @ same budget"):
        assert name in text


def test_the_cli_runs_the_study_without_a_database(capsys) -> None:
    """`make sim` on a clean checkout: no Docker, no network, no fixtures."""
    from liveness.__main__ import main

    assert main(["sim"]) == 0
    out = capsys.readouterr().out
    assert "2.6" in out or "2.5" in out
    assert "the tiering that failed" in out


# --------------------------------------------------------------- policy shapes


def test_a_policy_is_just_a_vector_of_intervals() -> None:
    """What makes "at equal budget" checkable rather than asserted: every
    policy returns the same thing, and cost and loss are computed from it by
    the same two functions."""
    imp = zipf_impressions(500, 100_000.0)
    policies = {
        "flat": flat(500, budget_rps=0.1),
        "tiered": hand_tiered(500, hot_n=50),
        "sqrt": sqrt_rule(imp, budget_rps=0.1, min_ttl_s=900, max_ttl_s=14 * 86_400),
    }
    for name, ttls in policies.items():
        outcome = evaluate(name, ttls, imp, lambda_per_day=LAM)
        assert len(ttls) == 500
        assert outcome.spend_rps == pytest.approx(spend_rps(ttls))
        assert 0 < outcome.stale_fraction < 1


def test_hand_tiering_states_its_intervals_and_discovers_its_cost() -> None:
    """Already the shape of the mistake: it takes no budget argument at all."""
    import inspect

    assert "budget" not in inspect.signature(hand_tiered).parameters


def test_concentration_handles_a_cut_past_the_end() -> None:
    rows = concentration([5.0, 3.0, 2.0], cuts=(2, 99))
    assert rows[-1] == (3, 1.0, 1.0)
