"""Configuration is load-bearing, so it is tested like code.

Three things are asserted here, and each one protects a claim made elsewhere:

* **every field carries an explanation and a provenance** — stops an unexplained
  constant from appearing later, which is how `lambda_per_day` would quietly
  turn from assumed into apparently-measured;
* **scale is a command, not a rewrite** — open item #2;
* **the validators reject configurations that are silently wrong** — a deck with
  no reserve, or a TTL window that is inverted.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from liveness.config import (
    BudgetSettings,
    Provenance,
    ScaleSettings,
    Scope,
    Settings,
    UnknownSettingError,
    assumed_fields,
    field_provenance,
    fields_with_scope,
    known_env_vars,
    load_settings,
    unknown_env_vars,
)

GROUPS = ("scale", "hazard", "budget", "freshness", "probe", "store")


# --------------------------------------------------------------- discipline


@pytest.mark.parametrize("group_name", GROUPS)
def test_every_field_explains_itself(settings: Settings, group_name: str) -> None:
    group = getattr(settings, group_name)
    rows = field_provenance(group)
    assert rows, f"{group_name} has no fields"
    for row in rows:
        assert row.why, f"{group_name}.{row.name} has no explanation"
        assert row.provenance in {p.value for p in Provenance}, (
            f"{group_name}.{row.name}: use setting(..., prov=Provenance.X)"
        )
        assert row.scope in {sc.value for sc in Scope}, (
            f"{group_name}.{row.name}: use setting(..., scope=Scope.X). "
            "Every value must say how far it is meant to reach."
        )


def test_assumed_values_are_listed_so_they_can_be_qualified(settings: Settings) -> None:
    assumed = assumed_fields(settings)
    assert "hazard.lambda_per_day" in assumed, (
        "lambda is not measured yet (open item #1); it must report as ASSUMED"
    )
    assert "scale.distinct_jobs" in assumed
    assert "scale.zipf_s" in assumed


def test_measured_values_are_not_mislabelled(settings: Settings) -> None:
    """Only numbers that came from an observation may claim MEASURED."""
    measured = [
        f"{g}.{row.name}"
        for g in GROUPS
        for row in field_provenance(getattr(settings, g))
        if row.provenance == Provenance.MEASURED.value
    ]
    assert measured == ["freshness.tier_c_s"], (
        f"unexpected MEASURED fields: {measured}. Every one must trace to a number "
        "in architecture.md that came from data, not from a decision."
    )


# --------------------------------------------------------------- derivation


def test_derived_scale_matches_the_architecture_figures(settings: Settings) -> None:
    # architecture.md §5.5: 100k users x 10 jobs x 2 sessions = 2,000,000/day
    assert settings.scale.impressions_per_day == 2_000_000
    assert settings.scale.user_job_pairs_per_day == 1_000_000
    # 5% of pairs, not of impressions: seeing a job twice is still one chance
    # to apply.  Computing it from impressions would overstate preflight by
    # sessions_per_day and halve the advantage claimed in §5.5.
    assert settings.scale.clicks_per_day == 50_000
    assert settings.scale.reserve_per_deck == 4
    assert settings.scale.users_per_job == pytest.approx(5.0)


def test_preflight_beats_board_load_verification_by_the_claimed_factor(
    settings: Settings,
) -> None:
    """architecture.md §5.5 rejects verify-on-view on a ~40x volume gap.

    Pinned as a test because it is the first number a reviewer will challenge,
    and because it is a consequence of the scale settings rather than a
    constant — change sessions_per_day and it must move.
    """
    assert settings.board_load_verification_rps == pytest.approx(23.1, abs=0.1)
    assert settings.preflight_rps == pytest.approx(0.58, abs=0.01)
    assert settings.preflight_advantage == pytest.approx(40.0, abs=0.5)


def test_flat_sweep_baseline_matches_section_7_1(settings: Settings) -> None:
    # 20,000 distinct jobs checked once a day = 0.23 req/s
    assert settings.flat_sweep_rps == pytest.approx(0.2315, abs=1e-4)


def test_the_advantage_is_exactly_sessions_times_one_over_ctr(settings: Settings) -> None:
    """Why 40x, stated as an identity rather than a measurement:

        impressions / clicks = (pairs x sessions) / (pairs x ctr) = sessions / ctr

    So the advantage does not depend on user count or deck size at all — only
    on how often people return and how often they apply.  Worth knowing before
    being asked whether it survives at a different scale.
    """
    expected = settings.scale.sessions_per_day / settings.scale.apply_ctr
    assert settings.preflight_advantage == pytest.approx(expected)


def test_median_lifetime_is_a_sanity_check_on_lambda(settings: Settings) -> None:
    # 2%/day implies a ~35-day median posting life, which is the number to
    # argue about when lambda is challenged
    assert settings.hazard.median_lifetime_days == pytest.approx(34.66, abs=0.01)


# --------------------------------------------------------------- open item #2


def test_scale_is_a_command_not_a_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LIVENESS_SCALE__N_USERS", "1000000")
    monkeypatch.setenv("LIVENESS_SCALE__DISTINCT_JOBS", "1000000")
    s = Settings(_env_file=None)

    assert s.scale.n_users == 1_000_000
    assert s.scale.impressions_per_day == 20_000_000
    # architecture.md §7.1 worst case: no deck overlap -> 11.57 req/s flat
    assert s.flat_sweep_rps == pytest.approx(11.57, abs=0.01)
    assert s.scale.users_per_job == pytest.approx(1.0)


def test_nested_override_reaches_one_group_without_touching_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LIVENESS_HAZARD__LAMBDA_PER_DAY", "0.05")
    s = Settings(_env_file=None)
    assert s.hazard.lambda_per_day == 0.05
    assert s.budget.probe_rps == 0.93


def test_a_misspelled_variable_is_detected() -> None:
    """A typo that is silently ignored is worse than a crash: the process would
    run at a scale nobody chose, while printing a configuration that looks
    deliberate.

    pydantic-settings will not catch this — it builds its input from the fields
    it knows about, so an unrecognised variable never reaches the model.  Tested
    here because the check is ours, not the library's.
    """
    assert unknown_env_vars({"LIVENESS_SCALE_N_USERS": "1"}) == ["LIVENESS_SCALE_N_USERS"]
    assert unknown_env_vars({"LIVENESS_SCALE__N_USERS": "1"}) == []
    assert unknown_env_vars({"PATH": "/usr/bin"}) == []


def test_loading_refuses_an_unrecognised_variable() -> None:
    with pytest.raises(UnknownSettingError, match="double underscore"):
        load_settings(environ={"LIVENESS_HAZARD_LAMBDA_PER_DAY": "0.5"}, _env_file=None)


def test_every_documented_variable_in_env_example_is_real() -> None:
    """`.env.example` is the first thing anyone copies. A name that has drifted
    out of the config would be silently ignored at every deployment."""
    example = Path(__file__).resolve().parents[1] / ".env.example"
    documented = {
        line.split("=", 1)[0].strip()
        for line in example.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#") and "=" in line
    }
    assert documented
    assert documented <= known_env_vars(), f"stale names: {sorted(documented - known_env_vars())}"


# --------------------------------------------------------------- validators


def test_a_deck_with_no_reserve_is_rejected() -> None:
    with pytest.raises(ValidationError, match="nothing to promote"):
        ScaleSettings(deck_size=8, jobs_shown=10)


def test_an_inverted_ttl_window_is_rejected() -> None:
    with pytest.raises(ValidationError, match="must be <"):
        BudgetSettings(min_ttl_s=1000, max_ttl_s=100)


@pytest.mark.parametrize("value", [0.0, 1.0, -0.1])
def test_lambda_outside_zero_one_is_rejected(value: float) -> None:
    from liveness.config import HazardSettings

    with pytest.raises(ValidationError):
        HazardSettings(lambda_per_day=value)


def test_tier_a_has_no_freshness_budget(settings: Settings) -> None:
    """None means 'never probe at preflight' — the feed sweep is authoritative
    (architecture.md §5.6), not 'no budget, so always probe'."""
    assert settings.freshness.tier_a_s is None
    assert settings.freshness.tier_c_s > settings.freshness.tier_b_s


# --------------------------------------------------------------- scope


def test_values_that_differ_per_source_are_seeds_not_constants(settings: Settings) -> None:
    """The answer to "won't one global constant break at scale?".

    It would, for these four.  Sources differ by two orders of magnitude —
    median age at delivery ran 0.4 to 116 days across the measured corpus — so
    one close hazard for all of them is wrong by construction.  They live in
    `source_policy`, one row per source (architecture.md §4.4).  What is
    configured here is what a source with no row yet inherits on day one.
    """
    seeds = fields_with_scope(settings, Scope.PER_SOURCE)
    assert set(seeds) == {
        "hazard.lambda_per_day",
        "budget.probe_rps",
        "budget.min_ttl_s",
        "budget.max_ttl_s",
    }, f"unexpected PER_SOURCE set: {seeds}"


def test_every_per_source_seed_has_a_column_in_source_policy(settings: Settings) -> None:
    """A seed with nowhere to be overridden is a global constant wearing a label.

    Checked against the DDL in architecture.md §4.4 until Part 2 brings the
    schema into the repo, at which point this reads schema.sql instead.
    """
    architecture = (Path(__file__).resolve().parents[1] / "architecture.md").read_text()
    ddl = architecture.split("CREATE TABLE source_policy", 1)[1].split(");", 1)[0]
    columns = {"lambda_per_day", "rps_limit", "min_ttl_s", "max_ttl_s"}
    for column in columns:
        assert column in ddl, f"source_policy has no {column} column to override the seed"


def test_sizing_values_never_execute(settings: Settings) -> None:
    """Named so the claim is unambiguous: these five feed the cost model and the
    simulator.  Being wrong about them misallocates budget — it cannot put a
    closed job in front of a user.  That is why a single global value is safe
    for them and not for lambda."""
    sizing = fields_with_scope(settings, Scope.SIZING)
    assert set(sizing) == {
        "scale.n_users",
        "scale.sessions_per_day",
        "scale.apply_ctr",
        "scale.distinct_jobs",
        "scale.zipf_s",
    }, f"unexpected SIZING set: {sizing}"


def test_every_field_has_exactly_one_scope(settings: Settings) -> None:
    total = sum(len(fields_with_scope(settings, sc)) for sc in Scope)
    declared = sum(len(field_provenance(getattr(settings, g))) for g in GROUPS)
    assert total == declared
