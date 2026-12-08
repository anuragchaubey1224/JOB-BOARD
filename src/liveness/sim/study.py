"""`make sim` — architecture.md §7.2, regenerated from the config.

The point of this module is that the central cost claim in the design document
is not a number somebody wrote down.  It is a function of six inputs, all of
them printed alongside the result with their provenance, and anyone who
disbelieves the 2.6x can change `zipf_s` and watch it move.

`run()` computes; `render()` formats.  Split so the tests assert on the
numbers rather than on a string, which is the difference between a test that
catches a broken derivation and a test that catches a changed heading.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from liveness.config import Settings
from liveness.scheduler.policy import priority
from liveness.sim.policies import Outcome, evaluate, flat, hand_tiered, sqrt_rule
from liveness.sim.workload import concentration, zipf_impressions

CUTS = (10, 100, 1_000, 5_000)
RANKS = (1, 10, 100, 1_000, 5_000, 20_000)


@dataclass(frozen=True, slots=True)
class BudgetPoint:
    """Flat against the sqrt-rule at one budget, which is the §7.2 table."""

    budget_rps: float
    flat: Outcome
    sqrt: Outcome

    @property
    def gain(self) -> float:
        return self.flat.stale_fraction / self.sqrt.stale_fraction


@dataclass(frozen=True, slots=True)
class Study:
    impressions: tuple[float, ...]
    lambda_per_day: float
    min_ttl_s: int
    max_ttl_s: int
    concentration: tuple[tuple[int, float, float], ...]
    points: tuple[BudgetPoint, ...]
    operating: BudgetPoint
    #: the hand-made policy, and the two things it has to be compared against
    tiered: Outcome
    tiered_vs_flat_same_budget: Outcome
    tiered_vs_sqrt_same_budget: Outcome
    daily_sweep: Outcome
    sensitivity: tuple[tuple[float, float], ...]


def run(settings: Settings, *, budgets: Sequence[float] | None = None) -> Study:
    n = settings.scale.distinct_jobs
    lam = settings.hazard.lambda_per_day
    lo, hi = settings.budget.min_ttl_s, settings.budget.max_ttl_s

    # Impressions here are distinct (user, job) pairs per day, not renders.
    # A job is stale-or-not once per user, however many times that user
    # scrolls past it, and `user_job_pairs_per_day` is the count that matches.
    impressions = zipf_impressions(n, settings.scale.user_job_pairs_per_day, settings.scale.zipf_s)

    if budgets is None:
        budgets = (settings.flat_sweep_rps, settings.budget.probe_rps, 2.0)

    points = tuple(
        BudgetPoint(
            budget_rps=b,
            flat=evaluate("flat", flat(n, budget_rps=b), impressions, lambda_per_day=lam),
            sqrt=evaluate(
                "sqrt-rule",
                sqrt_rule(impressions, budget_rps=b, min_ttl_s=lo, max_ttl_s=hi),
                impressions,
                lambda_per_day=lam,
            ),
        )
        for b in budgets
    )
    operating = next((p for p in points if p.budget_rps == settings.budget.probe_rps), points[-1])

    # The hand-made policy states intervals and learns its cost afterwards,
    # so its budget is an output.  Both honest comparisons follow from it.
    tiered_ttls = hand_tiered(n)
    tiered = evaluate("hand-tiered", tiered_ttls, impressions, lambda_per_day=lam)
    same = tiered.spend_rps
    tiered_vs_flat = evaluate(
        "flat @ same budget", flat(n, budget_rps=same), impressions, lambda_per_day=lam
    )
    tiered_vs_sqrt = evaluate(
        "sqrt @ same budget",
        sqrt_rule(impressions, budget_rps=same, min_ttl_s=lo, max_ttl_s=hi),
        impressions,
        lambda_per_day=lam,
    )
    daily = evaluate(
        "daily sweep",
        flat(n, budget_rps=settings.flat_sweep_rps),
        impressions,
        lambda_per_day=lam,
    )

    sensitivity = tuple(
        (
            s,
            _gain_at(
                zipf_impressions(n, settings.scale.user_job_pairs_per_day, s),
                budget_rps=settings.budget.probe_rps,
                lam=lam,
                lo=lo,
                hi=hi,
                n=n,
            ),
        )
        for s in (0.6, 0.8, 1.0, 1.2)
    )

    return Study(
        impressions=tuple(impressions),
        lambda_per_day=lam,
        min_ttl_s=lo,
        max_ttl_s=hi,
        concentration=tuple(concentration(impressions, CUTS)),
        points=points,
        operating=operating,
        tiered=tiered,
        tiered_vs_flat_same_budget=tiered_vs_flat,
        tiered_vs_sqrt_same_budget=tiered_vs_sqrt,
        daily_sweep=daily,
        sensitivity=sensitivity,
    )


def _gain_at(
    impressions: list[float], *, budget_rps: float, lam: float, lo: int, hi: int, n: int
) -> float:
    f = evaluate("f", flat(n, budget_rps=budget_rps), impressions, lambda_per_day=lam)
    q = evaluate(
        "q",
        sqrt_rule(impressions, budget_rps=budget_rps, min_ttl_s=lo, max_ttl_s=hi),
        impressions,
        lambda_per_day=lam,
    )
    return f.stale_fraction / q.stale_fraction


# --------------------------------------------------------------------------- #
#  rendering
# --------------------------------------------------------------------------- #


def render(study: Study, settings: Settings) -> list[str]:
    out: list[str] = []
    w = out.append

    def rule(title: str) -> None:
        w("")
        w(title)
        w("-" * len(title))

    w("architecture.md §7.2, recomputed")
    w("=" * 32)
    w("")
    w("Nothing below is a stored number.  Change an input and rerun.")

    rule("inputs")
    w(f"  distinct jobs          {settings.scale.distinct_jobs:>12,}   ASSUMED  §7.1")
    w(f"  impressions/day        {settings.scale.user_job_pairs_per_day:>12,}   derived")
    w(f"  zipf s                 {settings.scale.zipf_s:>12.2f}   ASSUMED  open item #4")
    w(f"  lambda/day             {study.lambda_per_day:>12.3f}   ASSUMED  open item #1")
    window = f"{study.min_ttl_s / 60:.0f} min .. {study.max_ttl_s / 86400:.0f} d"
    w(f"  ttl window           {window:>14}   CHOSEN")
    w(f"  probe budget           {settings.budget.probe_rps:>12.2f}   CHOSEN   req/s")

    rule("concentration — why a flat TTL wastes the budget")
    w("  top-N      % of jobs   % of impressions")
    for take, job_share, imp_share in study.concentration:
        w(f"  {take:>6,}      {job_share:>7.1%}             {imp_share:>6.1%}")
    w("")
    w("  If this column were flat, the sqrt-rule would reduce to a flat TTL")
    w("  and Part 5 would not exist.  The gain is the concentration.")

    rule("flat vs the sqrt-rule, at equal budget")
    w("  budget req/s      flat      sqrt-rule     gain")
    for p in study.points:
        w(
            f"  {p.budget_rps:>11.4f}   {p.flat.stale_fraction:>7.4%}   "
            f"{p.sqrt.stale_fraction:>10.4%}   {p.gain:>5.2f}x"
        )
    w("")
    w("  Budget is met, not approximated — the clamps are solved through,")
    w("  so both columns of each row really do cost the same:")
    for p in study.points:
        w(f"    flat {p.flat.spend_rps:.4f} req/s   vs   sqrt {p.sqrt.spend_rps:.4f} req/s")

    rule(f"the schedule at {study.operating.budget_rps:.2f} req/s")
    w("  rank    impressions/day    recheck every")
    ttls = study.operating.sqrt.ttl_s
    for r in RANKS:
        if r > len(ttls):
            continue
        secs = ttls[r - 1]
        at_floor = " (floor)" if secs <= study.min_ttl_s else ""
        w(f"  {r:>6,}   {study.impressions[r - 1]:>14,.0f}    {_human(secs):>12}{at_floor}")
    n_floor = sum(1 for t in ttls if t <= study.min_ttl_s)
    n_ceil = sum(1 for t in ttls if t >= study.max_ttl_s)
    w("")
    w(f"  {n_floor} jobs at the {study.min_ttl_s / 60:.0f}-minute floor, {n_ceil} at the ceiling.")

    rule("the tiering that failed")
    w('  "top 200 hourly, everything else every 72h" — the obvious intuition.')
    w("")
    w("  policy                    req/s      stale")
    for o in (
        study.tiered,
        study.daily_sweep,
        study.tiered_vs_flat_same_budget,
        study.tiered_vs_sqrt_same_budget,
    ):
        w(f"  {o.name:<22}  {o.spend_rps:>7.4f}   {o.stale_fraction:>8.4%}")
    w("")
    w("  Read all four rows, because the first two alone would be unfair:")
    cheaper = 1 - study.tiered.spend_rps / study.daily_sweep.spend_rps
    w(f"  the hand-made policy spends {cheaper:.0%} less than a daily sweep,")
    w("  so losing to it is not by itself an equal-budget defeat.  At its own")
    w(
        f"  budget it does beat flat ({study.tiered.stale_fraction:.4%} vs "
        f"{study.tiered_vs_flat_same_budget.stale_fraction:.4%})."
    )
    w("")
    w(
        f"  The indictment is the last row: the same {study.tiered.spend_rps:.4f} req/s, "
        f"allocated by the rule,"
    )
    ratio = study.tiered.stale_fraction / study.tiered_vs_sqrt_same_budget.stale_fraction
    w(
        f"  loses {study.tiered_vs_sqrt_same_budget.stale_fraction:.4%} instead of "
        f"{study.tiered.stale_fraction:.4%} — {ratio:.1f}x better for the same money."
    )
    w("  Hand-picked tiers are not a cheap approximation of the rule.  They")
    w("  are a different allocation that happens to be much worse.")

    rule("if zipf_s is wrong")
    w("  s        gain over flat")
    for s, gain in study.sensitivity:
        marker = "   <- assumed" if s == settings.scale.zipf_s else ""
        w(f"  {s:>4.1f}     {gain:>6.2f}x{marker}")
    w("")
    w("  The rule never loses to flat; a wrong s costs some of the win, not")
    w("  the win.  That is what makes shipping on an assumed exponent safe.")

    rule("linearisation")
    exact = study.operating.sqrt.exact_stale_fraction
    linear = study.operating.sqrt.stale_fraction
    w(f"  objective (lambda*T/2)   {linear:>9.4%}")
    w(f"  exact                    {exact:>9.4%}")
    w(f"  over-estimate            {linear / exact - 1:>9.1%}")
    w("")
    w("  The closed-form solution needs the linear objective.  The headline")
    w("  number is therefore slightly pessimistic, which is the direction to")
    w("  be wrong in.")

    rule("ordering, when more is due than there is budget for")
    w("  priority = impressions x P(closed since last check)")
    w("")
    w("  rank   last checked    priority")
    for r, hours in ((1, 1.0), (1, 24.0), (100, 24.0), (100, 24.0 * 7), (5_000, 24.0 * 7)):
        p = priority(
            study.impressions[r - 1],
            seconds_since_check=hours * 3600,
            lambda_per_day=study.lambda_per_day,
        )
        w(f"  {r:>5,}   {_human(hours * 3600):>12}   {p:>9.1f}")
    w("")
    w("  Rank 100 unchecked for a week outranks rank 1 unchecked for an hour.")
    w("  Popularity sets the interval; elapsed time breaks the ties.")
    w("")
    return out


def _human(seconds: float) -> str:
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f} min"
    if seconds < 48 * 3600:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} d"
