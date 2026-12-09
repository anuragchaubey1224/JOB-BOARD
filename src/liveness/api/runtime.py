"""The composition root: the one place that knows where anything comes from.

Every other module in this system takes its collaborators as arguments.  That
is what makes them testable without Docker, and it is only possible because
*somewhere* has to read a DSN, open a pool and hand the pieces out.  This is
that somewhere, and it is deliberately the only one — a test asserts no other
module constructs a connection.

What it also owns is the per-source tuning preflight needs.  `k` and the
policy rows change on the sweeper's cycle, and preflight runs in a different
process, so the API holds a snapshot and refreshes it.  Holding a *copy* is
the point: a policy change should take effect on a schedule rather than
halfway through a request.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from liveness.config import Settings, load_settings
from liveness.domain.enums import SourceClass
from liveness.domain.models import SourcePolicy
from liveness.gate.gate import LivenessGate
from liveness.preflight.service import PreflightService
from liveness.probes.http import HttpxFetcher
from liveness.scheduler.policy import BudgetInfeasible, solve_k
from liveness.store.pg import PostgresLivenessStore, connect
from liveness.store.ports import LivenessCache, LivenessStore
from liveness.store.redis_cache import RedisLivenessCache
from liveness.store.writer import LivenessWriter

logger = logging.getLogger(__name__)


#: Used only when a source has no snapshot yet. Deliberately not registered
#: anywhere and deliberately not a `source_policy` row: it exists to reschedule
#: one listing conservatively, not to describe a source.
UNKNOWN_SOURCE = SourcePolicy(
    source="<unknown>",
    source_class=SourceClass.UNKNOWN,
    rps_limit=0.1,
    daily_limit=1_000,
    lambda_per_day=0.02,
    min_ttl_s=900,
    max_ttl_s=86_400,
)


@dataclass
class Tuning:
    """Per-source policy and allocation constant, refreshed on a schedule.

    Separate from `plan_source` in Part 6 even though it solves the same `k`,
    because the two have different failure modes: the sweeper *must* have a
    budget or it cannot work, while the API only needs one to reschedule what
    it probes.  So this one degrades to a safe default instead of raising.
    """

    policies: dict[str, SourcePolicy] = field(default_factory=dict)
    k: dict[str, float] = field(default_factory=dict)

    async def refresh(self, store: LivenessStore) -> None:
        for policy in await store.source_policies():
            self.policies[policy.source] = policy
            impressions = await store.impressions_for(policy.source)
            self.k[policy.source] = _solve(policy, impressions)

    def policy_for(self, source: str) -> SourcePolicy:
        """The snapshot, or a conservative stand-in.

        A source can appear *between* refreshes — somebody adds a row, ingest
        starts delivering from it, and a user clicks one of its jobs before
        the next cycle. Raising here would turn that into a 500 on the Apply
        path for a reason that has nothing to do with the job.

        What preflight actually reads off a policy is the TTL window, so the
        stand-in only affects when the listing is next checked: the floor,
        which is the safe direction. The sweeper puts it on the real schedule
        at its next cycle, and the warning says it happened.
        """
        policy = self.policies.get(source)
        if policy is None:
            logger.warning("%s: no policy snapshot; rescheduling at the floor", source)
            return UNKNOWN_SOURCE
        return policy

    def k_for(self, source: str) -> float:
        # Same reasoning: an unsolved source reschedules at its own floor
        # rather than wrongly, so the listing comes back soon.
        return self.k.get(source) or float(self.policy_for(source).min_ttl_s)


def _solve(policy: SourcePolicy, impressions: list[float]) -> float:
    if not impressions:
        return float(policy.min_ttl_s)
    budget = min(
        max(policy.rps_limit, len(impressions) / policy.max_ttl_s),
        len(impressions) / policy.min_ttl_s,
    )
    try:
        return solve_k(
            impressions,
            budget_rps=budget,
            min_ttl_s=policy.min_ttl_s,
            max_ttl_s=policy.max_ttl_s,
        )
    except BudgetInfeasible:  # pragma: no cover - the clamp above prevents it
        logger.warning("%s: could not solve k; falling back to the floor", policy.source)
        return float(policy.min_ttl_s)


@dataclass
class Runtime:
    """Everything a request handler is allowed to reach for."""

    settings: Settings
    store: LivenessStore
    cache: LivenessCache
    writer: LivenessWriter
    gate: LivenessGate
    preflight: PreflightService
    tuning: Tuning
    _closers: list = field(default_factory=list)

    async def aclose(self) -> None:
        for close in reversed(self._closers):
            await close()


async def build(settings: Settings | None = None) -> Runtime:
    """Open everything and wire it together.  The only function in the package
    that constructs anything with a connection in it."""
    resolved = settings or load_settings()

    pool = await connect(resolved.store.postgres_dsn)
    store = PostgresLivenessStore(pool)
    await store.migrate()

    from redis.asyncio import Redis

    redis = Redis.from_url(resolved.store.redis_url, decode_responses=True)
    cache = RedisLivenessCache(redis)

    writer = LivenessWriter(store, cache)

    import httpx

    client = httpx.AsyncClient(
        timeout=resolved.probe.timeout_s,
        limits=httpx.Limits(max_connections=resolved.probe.max_concurrency),
    )
    fetcher = HttpxFetcher(client, max_redirects=resolved.probe.max_redirects)
    tuning = Tuning()
    await tuning.refresh(store)

    return Runtime(
        settings=resolved,
        store=store,
        cache=cache,
        writer=writer,
        gate=LivenessGate(cache, store, jobs_shown=resolved.scale.jobs_shown),
        preflight=PreflightService(
            store,
            writer,
            fetcher,
            k_for=tuning.k_for,
            policies=tuning.policy_for,
        ),
        tuning=tuning,
        _closers=[client.aclose, redis.aclose, pool.close],
    )
