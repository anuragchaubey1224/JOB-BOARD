"""Three ways to allocate a probe budget, so they can be compared.

Each returns a TTL per job, in seconds, rank 1 first.  That is the whole
interface: a policy is a vector of intervals, and everything else — what it
costs, what it loses — is computed from that by `scheduler.policy`.  Keeping
the policies output-compatible is what makes "at equal budget" checkable
rather than asserted.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from liveness.scheduler.policy import (
    exact_stale_fraction,
    expected_stale_fraction,
    schedule_ttls,
    spend_rps,
)


@dataclass(frozen=True, slots=True)
class Outcome:
    """What a policy cost and what it lost."""

    name: str
    ttl_s: tuple[float, ...]
    spend_rps: float
    stale_fraction: float
    exact_stale_fraction: float

    @property
    def stale_per_million(self) -> float:
        return self.stale_fraction * 1_000_000


def evaluate(
    name: str,
    ttl_s: Sequence[float],
    impressions: Sequence[float],
    *,
    lambda_per_day: float,
) -> Outcome:
    return Outcome(
        name=name,
        ttl_s=tuple(ttl_s),
        spend_rps=spend_rps(ttl_s),
        stale_fraction=expected_stale_fraction(impressions, ttl_s, lambda_per_day=lambda_per_day),
        exact_stale_fraction=exact_stale_fraction(
            impressions, ttl_s, lambda_per_day=lambda_per_day
        ),
    )


# --------------------------------------------------------------------------- #


def flat(n_jobs: int, *, budget_rps: float) -> list[float]:
    """One interval for everything: `n / B`.

    The baseline, and not a straw man — at the budget of a daily sweep it is
    exactly "check every job once a day", which is what most systems that
    think about this at all actually do.
    """
    if budget_rps <= 0:
        raise ValueError(f"budget_rps must be positive, got {budget_rps}")
    return [n_jobs / budget_rps] * n_jobs


def hand_tiered(
    n_jobs: int, *, hot_n: int = 200, hot_ttl_s: float = 3_600, cold_ttl_s: float = 259_200
) -> list[float]:
    """ "Top 200 hourly, everything else every 72 hours."

    The intuition anyone reaches for first, kept in the repo because it is
    wrong and the way it is wrong is instructive.  Note it takes no budget: a
    hand-made policy *states* intervals and discovers its cost afterwards,
    which is already the shape of the mistake.
    """
    if hot_n < 0:
        raise ValueError(f"hot_n must not be negative, got {hot_n}")
    hot = min(hot_n, n_jobs)
    return [hot_ttl_s] * hot + [cold_ttl_s] * (n_jobs - hot)


def sqrt_rule(
    impressions: Sequence[float],
    *,
    budget_rps: float,
    min_ttl_s: float,
    max_ttl_s: float,
) -> list[float]:
    """§7.2, solved under the clamps."""
    return schedule_ttls(
        impressions,
        budget_rps=budget_rps,
        min_ttl_s=min_ttl_s,
        max_ttl_s=max_ttl_s,
    )
