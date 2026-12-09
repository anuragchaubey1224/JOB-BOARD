"""How often to recheck a job, and which job to recheck first.

Pure arithmetic. No clock of its own, no config, no store — the layering test
holds this module to `domain` only, because the whole argument of §7.2 is that
this is *derived* rather than tuned, and a derivation that reaches for a
settings object is one nobody can check.

The derivation, from architecture.md §7.2:

    minimise   sum impi * lambda * Ti / 2        expected stale impressions
    subject to sum 1 / Ti = B                    probe budget

    L       = sum impi*lambda*Ti/2 + mu*(sum 1/Ti - B)
    dL/dTi  = impi*lambda/2 - mu/Ti^2 = 0
    =>  Ti  = sqrt( 2*mu / (lambda * impi) )   proportional to 1/sqrt(impi)

Two consequences worth stating because both are counter-intuitive:

* `lambda` cancels out of the *allocation*. It sets the absolute loss and it
  sets `priority`, but the shape of the schedule does not depend on how fast
  jobs close. So the one ASSUMED number in this system cannot distort the
  thing it looks most likely to distort.
* The multiplier `mu` is not interesting; what matters is the single constant
  `k = sqrt(2*mu/lambda)` that the budget pins down. Solving for `k` is the
  only numerical step here, and `solve_k` does it under the clamps rather than
  around them.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta

SECONDS_PER_DAY = 86_400.0

#: Bisection stops when the bracket is this close in relative terms.  The
#: quantity being solved for is a time constant in seconds; a part in a
#: million of it is far below the resolution of anything downstream.
_TOLERANCE = 1e-9
_MAX_ITERATIONS = 200


class BudgetInfeasible(ValueError):
    """The budget cannot be met without violating a TTL clamp.

    Raised rather than silently saturating, because both directions mean a
    real misconfiguration that silence would hide:

    * budget above `n / min_ttl_s` — the floor stops us spending that much,
      so quota is being bought that cannot be used;
    * budget below `n / max_ttl_s` — the ceiling forces us to spend more than
      that, so the stated budget will be exceeded no matter what.
    """


# --------------------------------------------------------------------------- #
#  the rule
# --------------------------------------------------------------------------- #


def ttl_seconds(impressions: float, *, k: float, min_ttl_s: float, max_ttl_s: float) -> float:
    """`k / sqrt(impressions)`, clamped.

    `max(impressions, 1)` rather than a guard: a job nobody has been shown has
    no expected harm at all, and the clamp would send it to `max_ttl_s`
    anyway.  Treating it as one impression keeps the function total and lands
    it in the same place.
    """
    if k <= 0:
        raise ValueError(f"k must be positive, got {k}")
    _check_window(min_ttl_s, max_ttl_s)
    raw = k / math.sqrt(max(impressions, 1.0))
    return min(max(raw, min_ttl_s), max_ttl_s)


def spend_rps(ttl_s: Sequence[float]) -> float:
    """What a schedule costs: one request per TTL, summed."""
    return sum(1.0 / t for t in ttl_s)


def solve_k(
    impressions: Sequence[float],
    *,
    budget_rps: float,
    min_ttl_s: float,
    max_ttl_s: float,
) -> float:
    """Find the `k` whose clamped schedule spends exactly `budget_rps`.

    **The clamps are inside the loop, not applied afterwards.**  This is the
    one implementation detail in Part 5 that is easy to get wrong and quiet
    when wrong: scaling first and clamping second produces a schedule that no
    longer meets the budget constraint, so every comparison against a flat
    policy at "equal budget" is then a comparison at two different budgets.
    `test_clamping_after_scaling_breaks_the_budget` is that bug, written down.

    Spend is continuous and strictly decreasing in `k` over the region where
    any job is unclamped, so bisection is exact and needs no derivative.  The
    bracket comes from the clamps themselves: all-at-floor is the most that
    can be spent and all-at-ceiling the least.
    """
    _check_window(min_ttl_s, max_ttl_s)
    if budget_rps <= 0:
        raise ValueError(f"budget_rps must be positive, got {budget_rps}")
    if not impressions:
        raise ValueError("impressions must not be empty")

    n = len(impressions)
    most = n / min_ttl_s
    least = n / max_ttl_s
    if budget_rps > most:
        raise BudgetInfeasible(
            f"budget {budget_rps:.4f} rps exceeds what {n} jobs can absorb at the "
            f"{min_ttl_s:.0f}s floor ({most:.4f} rps): the quota cannot be spent"
        )
    if budget_rps < least:
        raise BudgetInfeasible(
            f"budget {budget_rps:.4f} rps is below the {max_ttl_s:.0f}s ceiling's "
            f"cost for {n} jobs ({least:.4f} rps): the budget will be exceeded"
        )

    # The roots are the only thing the loop needs from `impressions`, and they
    # do not change with `k`.  Hoisting them turns ~50 passes over 20,000 jobs
    # from 10^6 square roots into 20,000, which is the difference between
    # `make sim` being instant and being noticeable.
    roots = [math.sqrt(max(i, 1.0)) for i in impressions]

    # Any k outside this bracket lands entirely on one clamp.
    lo = min_ttl_s * min(roots)
    hi = max_ttl_s * max(roots)
    for _ in range(_MAX_ITERATIONS):
        mid = (lo + hi) / 2.0
        if _spend_at(mid, roots, min_ttl_s, max_ttl_s) > budget_rps:
            lo = mid  # spending too much: lengthen the intervals
        else:
            hi = mid
        if hi - lo < _TOLERANCE * hi:
            break
    return (lo + hi) / 2.0


def _spend_at(k: float, roots: Sequence[float], min_ttl_s: float, max_ttl_s: float) -> float:
    """`sum 1/T` for a given `k`, with the clamps applied per job.

    Inlined rather than built from `ttl_seconds` and `spend_rps` because this
    runs tens of times per solve over every job in the corpus.  The clamp
    expression is kept identical to `ttl_seconds` so that the budget this
    function solves for is the budget the schedule actually costs —
    `test_the_solved_schedule_spends_exactly_its_budget` checks the two
    against each other rather than trusting the comment.
    """
    return sum(1.0 / min(max(k / r, min_ttl_s), max_ttl_s) for r in roots)


def schedule_ttls(
    impressions: Sequence[float],
    *,
    budget_rps: float,
    min_ttl_s: float,
    max_ttl_s: float,
) -> list[float]:
    """The whole allocation: solve for `k`, then apply it."""
    k = solve_k(impressions, budget_rps=budget_rps, min_ttl_s=min_ttl_s, max_ttl_s=max_ttl_s)
    return [ttl_seconds(i, k=k, min_ttl_s=min_ttl_s, max_ttl_s=max_ttl_s) for i in impressions]


# --------------------------------------------------------------------------- #
#  the objective, and how wrong it is
# --------------------------------------------------------------------------- #


def expected_stale_fraction(
    impressions: Sequence[float], ttl_s: Sequence[float], *, lambda_per_day: float
) -> float:
    """The quantity §7.2 minimises: impression-weighted `lambda*T/2`.

    A job that closes at a uniform point in its recheck interval is stale for
    half of it on average, so `lambda*T/2` is the share of its impressions
    served after it closed.  This is the *linearised* form, and it is the
    objective rather than the truth for one reason: it is what makes the
    Lagrangian solvable in closed form.  `exact_stale_fraction` is the truth,
    and `test_the_linearised_objective_is_close_enough_to_the_truth` measures
    the gap instead of asserting there is none.
    """
    _check_hazard(lambda_per_day)
    total = sum(impressions)
    if total <= 0:
        return 0.0
    lam_per_s = lambda_per_day / SECONDS_PER_DAY
    weighted = sum(i * lam_per_s * t / 2.0 for i, t in zip(impressions, ttl_s, strict=True))
    return weighted / total


def exact_stale_fraction(
    impressions: Sequence[float], ttl_s: Sequence[float], *, lambda_per_day: float
) -> float:
    """The same quantity without the small-`lambda*T` approximation.

    Averaging `1 - exp(-lambda*t)` over the interval gives
    `1 - (1 - exp(-lambda*T)) / (lambda*T)`, which the linear form
    over-estimates — by under 1% at the operating point and by about 9% on a
    job sitting at the 14-day ceiling.  Reported so the headline number can be
    read as slightly pessimistic rather than merely approximate.
    """
    _check_hazard(lambda_per_day)
    total = sum(impressions)
    if total <= 0:
        return 0.0
    lam_per_s = lambda_per_day / SECONDS_PER_DAY
    weighted = 0.0
    for imp, ttl in zip(impressions, ttl_s, strict=True):
        x = lam_per_s * ttl
        # 1 - (1 - e^-x)/x, written with expm1 so it stays accurate as x -> 0.
        weighted += imp * ((1.0 + math.expm1(-x) / x) if x > 0 else 0.0)
    return weighted / total


# --------------------------------------------------------------------------- #
#  ordering
# --------------------------------------------------------------------------- #


def priority(impressions: float, *, seconds_since_check: float, lambda_per_day: float) -> float:
    """Expected harm: impressions x P(closed since the last check).

    What the sweeper orders by when more jobs are due than there is budget to
    check.  Deliberately *not* the linearised form used in the objective:
    there is no closed-form solution to preserve here, only an ordering, so it
    costs nothing to be exact — and the jobs this number has to rank correctly
    are precisely the long-uncomputed ones where the two forms disagree most.
    """
    _check_hazard(lambda_per_day)
    if seconds_since_check < 0:
        raise ValueError(f"seconds_since_check must not be negative, got {seconds_since_check}")
    lam_per_s = lambda_per_day / SECONDS_PER_DAY
    return max(impressions, 0.0) * -math.expm1(-lam_per_s * seconds_since_check)


def backoff_ttl_s(
    consecutive_fail: int,
    *,
    base_ttl_s: float,
    max_ttl_s: float,
    factor: float = 2.0,
    jitter: float = 0.0,
) -> float:
    """How long to wait after a probe that learned nothing (§8).

    The popularity rule answers "how often is this job worth checking".  It is
    the wrong question after a failure, where the answer depends on the
    *source* being unwell rather than on the job being popular — a timing-out
    host is one whose most popular jobs are exactly the ones worth not
    hammering.  So a failed listing leaves the sqrt-rule entirely and comes
    back on a doubling interval until it answers.

    `jitter` is a fraction in [0, 1) that the caller supplies, typically
    `random.random()`; the result is spread over `(cap/2, cap]`.  Not
    decoration: without it, a source that fails a whole batch retries that
    whole batch at the same instant, forever — which is indistinguishable,
    from the source's side, from being attacked by the system that it just
    stopped answering.  The default of 0 keeps it deterministic for tests, and
    the sweeper passes a real number.
    """
    if consecutive_fail < 1:
        raise ValueError(f"backoff is for failures; consecutive_fail was {consecutive_fail}")
    if factor <= 1:
        raise ValueError(f"factor must exceed 1, got {factor}")
    if not 0.0 <= jitter < 1.0:
        raise ValueError(f"jitter must be in [0, 1), got {jitter}")
    _check_window(base_ttl_s, max_ttl_s + 1e-9)
    cap = min(base_ttl_s * factor ** (consecutive_fail - 1), max_ttl_s)
    return cap * (1.0 - 0.5 * jitter)


def interval_after_probe(
    *,
    is_failure: bool,
    impressions: float,
    consecutive_fail: int,
    k: float,
    min_ttl_s: float,
    max_ttl_s: float,
    jitter: float = 0.0,
) -> float:
    """When to look again, from whichever evidence applies.

    Two callers, and they must not disagree.  The sweeper reschedules after a
    swept probe; preflight reschedules after a clicked one — and if preflight
    used a different rule, a click would quietly move a job onto a schedule
    the budget was never solved for.  §5.6's "clicks subsidise the sweep" only
    works if a clicked probe counts as the same probe.

    `consecutive_fail` is the count *before* this probe; a failure makes it one
    higher.
    """
    if is_failure:
        return backoff_ttl_s(
            consecutive_fail + 1,
            base_ttl_s=min_ttl_s,
            max_ttl_s=max_ttl_s,
            jitter=jitter,
        )
    return ttl_seconds(impressions, k=k, min_ttl_s=min_ttl_s, max_ttl_s=max_ttl_s)


def next_check_at(
    *, now: datetime, impressions: float, k: float, min_ttl_s: float, max_ttl_s: float
) -> datetime:
    """`now + ttl`, which is the only thing the sweeper actually writes.

    Takes `now` rather than reading a clock so a replay can schedule history.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    ttl = ttl_seconds(impressions, k=k, min_ttl_s=min_ttl_s, max_ttl_s=max_ttl_s)
    return now + timedelta(seconds=ttl)


# --------------------------------------------------------------------------- #


def _check_window(min_ttl_s: float, max_ttl_s: float) -> None:
    if min_ttl_s <= 0:
        raise ValueError(f"min_ttl_s must be positive, got {min_ttl_s}")
    if min_ttl_s >= max_ttl_s:
        raise ValueError(f"min_ttl_s ({min_ttl_s}) must be < max_ttl_s ({max_ttl_s})")


def _check_hazard(lambda_per_day: float) -> None:
    if not 0 < lambda_per_day < 1:
        raise ValueError(f"lambda_per_day must be in (0, 1), got {lambda_per_day}")
