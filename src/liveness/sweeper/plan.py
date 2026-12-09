"""What a source needs before anything is probed against it.

Three things, and they are on three different cadences, which is the reason
this is its own step rather than a constructor argument:

* the **policy** is a row, changed by a human, read every cycle (§4.4);
* the **bucket** is per-process state that must outlive a batch, or the rate
  limit is only a limit within one batch;
* `k` is derived from the whole impression distribution, so recomputing it per
  batch would be a table scan per batch — the exact cost §7.3 exists to avoid.

Planning happens once a cycle; a cycle then runs many batches against the
plan.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from liveness.domain.models import SourcePolicy
from liveness.scheduler.policy import solve_k
from liveness.scheduler.quota import TokenBucket
from liveness.store.ports import LivenessStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SourcePlan:
    policy: SourcePolicy
    bucket: TokenBucket
    k: float
    #: listings the allocation was solved over; 0 means nothing to sweep
    population: int

    @property
    def source(self) -> str:
        return self.policy.source


async def plan_source(store: LivenessStore, policy: SourcePolicy) -> SourcePlan:
    """Solve this source's allocation against its own quota and its own hazard."""
    impressions = await store.impressions_for(policy.source)
    bucket = TokenBucket(policy.rps_limit)

    if not impressions:
        # Nothing live on this source. `solve_k` has no distribution to work
        # with, and a k of min_ttl is the value every schedule would collapse
        # to anyway once the first listing arrives.
        return SourcePlan(policy=policy, bucket=bucket, k=float(policy.min_ttl_s), population=0)

    budget = _spendable(policy, len(impressions))
    k = solve_k(
        impressions,
        budget_rps=budget,
        min_ttl_s=policy.min_ttl_s,
        max_ttl_s=policy.max_ttl_s,
    )
    return SourcePlan(policy=policy, bucket=bucket, k=k, population=len(impressions))


def _spendable(policy: SourcePolicy, n: int) -> float:
    """The budget the clamps can actually express, which is not always `rps_limit`.

    Both ends bind in practice and neither is an error:

    * a source with 40 live listings and a 1 req/s allowance cannot spend it —
      40 jobs at the 15-minute floor is 0.044 req/s, and probing faster than
      the floor is not more information, it is the same page again;
    * a source with 500,000 listings and a tiny allowance cannot stay under it
      — the 14-day ceiling alone costs more than the quota.

    `solve_k` refuses both rather than saturating, because as a *configuration*
    they mean something is wrong.  Here they are routine, so the budget is
    clamped into the feasible range and the bucket still enforces the real
    limit.  The second case is logged as a warning: it means this source is
    being probed faster than it has agreed to.
    """
    cheapest = n / policy.max_ttl_s  # everything parked on the ceiling
    dearest = n / policy.min_ttl_s  # everything pressed against the floor

    if policy.rps_limit < cheapest:
        logger.warning(
            "%s: %d listings at the %dd ceiling cost %.4f req/s but the quota is "
            "%.4f req/s — the ceiling wins and the source is over-probed",
            policy.source,
            n,
            policy.max_ttl_s // 86_400,
            cheapest,
            policy.rps_limit,
        )
        return cheapest
    return min(policy.rps_limit, dearest)
