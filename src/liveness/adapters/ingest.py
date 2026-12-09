"""Write adapted records into `job` + `listing_liveness`.

Separate from `delivery.py` because mapping and writing fail differently. A
mapping bug is deterministic and testable with no database; a write is a
transaction that can conflict. Keeping them apart means the hard thinking in
`delivery.py` is checked by tests that run in milliseconds.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from liveness.adapters.delivery import Adapted, adapt_payload
from liveness.domain.enums import SourceClass
from liveness.store.ports import LivenessStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PolicySeed:
    """Starting values for a source nobody has configured yet.

    Every number here is **ASSUMED** and meant to be replaced. `lambda_per_day`
    especially: §4.5 exists so the observed open→closed transitions in
    `probe_log` can replace these with a fitted hazard per source. Until there
    is enough history, a seed that is roughly right and clearly labelled beats
    a constant buried in code — which is the whole argument for
    `source_policy` being a table (§4.4).
    """

    rps_limit: float
    daily_limit: int
    lambda_per_day: float
    min_ttl_s: int
    max_ttl_s: int


#: By class rather than by name, because a source we have never seen still has
#: to get a sane schedule on the day it first appears. A new careers page
#: should not wait for a human to write a row before anything checks it.
DEFAULT_SEEDS: dict[SourceClass, PolicySeed] = {
    # One feed read lists every open req, so the request budget barely binds
    # and the floor can be tight. The corpus's oldest listings are here
    # (greenhouse median age 116 days), which is a low hazard, not a stale
    # feed: these boards keep reqs open a long time.
    SourceClass.AUTHORITATIVE: PolicySeed(2.0, 50_000, 0.010, 900, 86_400),
    # A direct page, one request per listing, no serious limit.
    SourceClass.SCRAPEABLE: PolicySeed(1.0, 20_000, 0.030, 1_800, 604_800),
    # Rate-limited or bot-protected, and 64% of the corpus. The low rps is the
    # entire reason §7's budget work exists.
    SourceClass.HARD: PolicySeed(0.2, 5_000, 0.020, 3_600, 1_209_600),
    # Treated as HARD until classified — the expensive, safe direction.
    SourceClass.UNKNOWN: PolicySeed(0.1, 1_000, 0.020, 3_600, 1_209_600),
}


@dataclass
class IngestReport:
    """What one delivery did. Returned rather than logged, because the numbers
    that matter here are the ones nobody looks for until something is wrong."""

    jobs: int = 0
    listings: int = 0
    sources_created: list[str] = field(default_factory=list)
    rejected: list[tuple[str, str]] = field(default_factory=list)
    collapsed_jobs: int = 0
    merged_upstream: int = 0

    @property
    def listings_per_job(self) -> float:
        """Above 1.0 means identity is doing work — the same role reaching us
        from more than one board, which is exactly the case R2 turns on."""
        return self.listings / self.jobs if self.jobs else 0.0


async def ensure_source_policies(
    store: LivenessStore, rows: list[Adapted], *, known: set[str] | None = None
) -> list[str]:
    """Create a policy row for any source this delivery introduced.

    Idempotent: a source already configured is left exactly as it is. A seed
    is a starting point, and overwriting a tuned row with a default every time
    a job arrives would make tuning impossible to keep.
    """
    configured = known
    if configured is None:
        configured = {policy.source for policy in await store.source_policies()}

    created: list[str] = []
    for row in rows:
        source = row.listing.source
        if source in configured:
            continue
        seed = DEFAULT_SEEDS[row.listing.source_class]
        await store.upsert_source_policy(
            source,
            source_class=row.listing.source_class,
            rps_limit=seed.rps_limit,
            daily_limit=seed.daily_limit,
            lambda_per_day=seed.lambda_per_day,
            min_ttl_s=seed.min_ttl_s,
            max_ttl_s=seed.max_ttl_s,
        )
        configured.add(source)
        created.append(source)
        logger.info("seeded source_policy for %s (%s)", source, row.listing.source_class.name)
    return created


async def ingest(store: LivenessStore, payload: dict[str, Any], *, now: datetime) -> IngestReport:
    """One delivery → rows in `job` and `listing_liveness`.

    **New listings are due immediately.** `next_check_at = now` rather than
    some seeded interval, because we have never checked this listing and have
    no evidence about it at all — it is written UNCERTAIN, and the honest
    thing to do with an unchecked listing is check it. The sweeper puts it on
    the real √-rule schedule the moment it has one observation.

    Identity is resolved against what is already stored, so a job that arrived
    last week under a different spelling of its employer collapses onto the
    same `job_key` rather than becoming a second job that closes separately.
    """
    known_companies = await store.company_keys()
    rows, rejected = adapt_payload(payload, now=now, known_companies=known_companies)

    report = IngestReport(rejected=rejected)
    report.sources_created = await ensure_source_policies(store, rows)

    seen_jobs: set[str] = set()
    for row in rows:
        if row.job.job_key not in seen_jobs:
            await store.upsert_job(row.job)
            seen_jobs.add(row.job.job_key)
        await store.upsert_listing(row.listing, next_check_at=now, posted_at=row.posted_at)
        report.listings += 1
        report.merged_upstream += len(row.collapsed)

    report.jobs = len(seen_jobs)
    report.collapsed_jobs = len(rows) - len(seen_jobs)
    return report
