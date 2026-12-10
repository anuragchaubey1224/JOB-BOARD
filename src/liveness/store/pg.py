"""Postgres: the truth, and the single writer.

The one design decision worth defending here is that **the rollup runs in
Python, not in SQL.**  It would be a plausible CASE expression, and it would be
the second implementation of the precedence in architecture.md §4.3 — the one
without the truth table, the one that drifts.  `domain.roll_up` is the only
place that logic exists; this module's job is to assemble its input inside a
transaction and store its answer.

The cost is one extra round trip per verdict, which is paid by a process that
is already waiting on the network for every probe it makes.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import asyncpg

from liveness.domain.enums import Liveness, ProbeKind, RollupRule, SourceClass
from liveness.domain.models import (
    DeckItem,
    Job,
    JobVerdict,
    Listing,
    ListingObservation,
    SourcePolicy,
    Verdict,
)
from liveness.domain.rollup import roll_up
from liveness.store.migrate import apply_all
from liveness.store.ports import Claim, StoreMetrics, VerdictApplied

logger = logging.getLogger(__name__)


async def connect(dsn: str, *, min_size: int = 2, max_size: int = 10) -> asyncpg.Pool:
    """A pool, not a connection.

    `apply_verdict` holds a row lock for the length of its transaction, so
    concurrent sweeper workers need concurrent connections or they serialise on
    the pool instead of on the data.
    """
    pool = await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size)
    assert pool is not None  # create_pool only returns None when passed a loop
    return pool


#: `priority = impressions x P(closed since the last check)`, the ordering in
#: `scheduler.policy.priority`, written in SQL so the queue and the simulator
#: rank listings the same way.
#:
#: **Computed, not stored.** `listing_liveness` used to carry a `priority`
#: column with an index on it, and both `ORDER BY`s read it -- but nothing
#: ever wrote it, so every row held the `DEFAULT 0` and the queue silently
#: degraded to its tiebreaker. The sim proved a cost argument the database did
#: not implement. Storing the number would bring that failure back in a
#: slower form: it depends on `now()` and on impressions that move between
#: probes, so a stored copy is stale the moment it is written.
#:
#: A never-checked listing gets its full impressions: no evidence at all is
#: maximal expected harm, which is why the long tail of a rate-limited source
#: reaches the head of the queue instead of waiting behind rows already known.
#:
#: The cost is that no index can serve this ordering; the due set per source
#: per cycle is sorted instead. At this system's stated scale that set is
#: hundreds of rows. Revisit if a single source ever has ~1e5 due at once.
_PRIORITY_SQL = """
    CASE
      WHEN last_checked_at IS NULL THEN impressions::double precision
      ELSE impressions * (1 - exp(
             -(coalesce((SELECT lambda_per_day FROM source_policy WHERE source = $1), 0.02)
               / 86400.0)
             * extract(epoch FROM ($2 - last_checked_at))))
    END
"""


class PostgresLivenessStore:
    """Implements `ports.LivenessStore`."""

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    # -- schema ---------------------------------------------------------- #

    async def migrate(self) -> list[str]:
        async with self._pool.acquire() as conn:
            return await apply_all(conn)

    # -- ingest ---------------------------------------------------------- #

    async def upsert_source_policy(
        self,
        source: str,
        *,
        source_class: SourceClass,
        rps_limit: float,
        daily_limit: int,
        lambda_per_day: float,
        min_ttl_s: int,
        max_ttl_s: int,
        enabled: bool = True,
    ) -> None:
        await self._pool.execute(
            """
            INSERT INTO source_policy (source, source_class, rps_limit, daily_limit,
                                       lambda_per_day, min_ttl_s, max_ttl_s, enabled)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (source) DO UPDATE SET
                source_class   = EXCLUDED.source_class,
                rps_limit      = EXCLUDED.rps_limit,
                daily_limit    = EXCLUDED.daily_limit,
                lambda_per_day = EXCLUDED.lambda_per_day,
                min_ttl_s      = EXCLUDED.min_ttl_s,
                max_ttl_s      = EXCLUDED.max_ttl_s,
                enabled        = EXCLUDED.enabled,
                updated_at     = now()
            """,
            source,
            int(source_class),
            rps_limit,
            daily_limit,
            lambda_per_day,
            min_ttl_s,
            max_ttl_s,
            enabled,
        )

    async def upsert_job(self, job: Job) -> None:
        await self._pool.execute(
            """
            INSERT INTO job (job_key, title_norm, company_key, location_norm, first_seen_at)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (job_key) DO UPDATE SET
                -- first_seen_at only ever moves earlier: a job's age is the age
                -- of its earliest sighting, and age feeds the survival prior.
                first_seen_at = LEAST(job.first_seen_at, EXCLUDED.first_seen_at)
            """,
            job.job_key,
            job.title_norm,
            job.company_key,
            job.location_norm,
            job.first_seen_at,
        )

    async def hazard_exposure(self) -> dict[str, tuple[int, float]]:
        """Observed closures and listing-days, per source, from `probe_log`.

        One row per listing first: the first time it was seen **open**, its
        last observation, and the first time it was seen closed.  Exposure
        runs from the first open observation to the closure, or to the last
        observation when it is still open — which is what makes open listings
        *censored* rather than excluded.  Excluding them would count only the
        listings that died and bias the hazard upward.

        A listing that was already closed the first time we looked is dropped
        entirely.  We never watched it while it was open, so it carries an
        event with no exposure: a left-truncated observation masquerading as
        an instantaneous failure.
        """
        rows = await self._pool.fetch(
            """
            WITH observed AS (
                SELECT stable_job_id,
                       min(probed_at) FILTER (WHERE outcome = 0)  AS first_open,
                       max(probed_at)                             AS last_seen,
                       min(probed_at) FILTER (WHERE outcome = 1)  AS closed_at
                FROM probe_log
                GROUP BY stable_job_id
            )
            SELECT l.source,
                   count(*) FILTER (WHERE o.closed_at IS NOT NULL)  AS closures,
                   coalesce(sum(extract(epoch FROM (
                       coalesce(o.closed_at, o.last_seen) - o.first_open
                   ))), 0) / 86400.0                                AS exposure_days
            FROM observed o
            JOIN listing_liveness l USING (stable_job_id)
            -- A listing we never saw open tells us nothing about how fast
            -- open listings close: it was already shut when we arrived, so
            -- its "event" is an artefact of when we started looking, not a
            -- transition we observed. Counting it would inflate the numerator
            -- with no matching exposure in the denominator.
            WHERE o.first_open IS NOT NULL
              AND (o.closed_at IS NULL OR o.closed_at > o.first_open)
            GROUP BY l.source
            ORDER BY l.source
            """
        )
        return {r["source"]: (r["closures"], float(r["exposure_days"])) for r in rows}

    async def company_keys(self) -> list[str]:
        """Distinct `company_key`s, for ingest's identity resolver."""
        rows = await self._pool.fetch("SELECT DISTINCT company_key FROM job")
        return [r["company_key"] for r in rows]

    async def upsert_listing(
        self, listing: Listing, *, next_check_at: datetime, posted_at: datetime | None = None
    ) -> None:
        """Insert a newly seen listing, or refresh the parts a re-ingest knows.

        A re-ingest never touches liveness: `state`, `evidence` and
        `last_checked_at` belong to the probe layer.  A source handing us the
        same listing again is not a statement that the job is open — it is a
        statement that the source still has a record of it, which is exactly
        the mistake this whole system exists to stop making.
        """
        await self._pool.execute(
            """
            INSERT INTO listing_liveness (
                stable_job_id, job_key, source, apply_url, ats_board, ats_req_id,
                state, evidence, confidence, next_check_at, posted_at, etag, last_modified
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 0.0, $9, $10, $11, $12)
            ON CONFLICT (stable_job_id) DO UPDATE SET
                apply_url     = EXCLUDED.apply_url,
                ats_board     = EXCLUDED.ats_board,
                ats_req_id    = EXCLUDED.ats_req_id,
                posted_at     = COALESCE(listing_liveness.posted_at, EXCLUDED.posted_at)
            """,
            listing.stable_job_id,
            listing.job_key,
            listing.source,
            listing.apply_url,
            listing.ats_board,
            listing.ats_req_id,
            int(Liveness.UNCERTAIN),
            int(ProbeKind.UNCHECKED),
            next_check_at,
            posted_at,
            listing.etag,
            listing.last_modified,
        )

    # -- the single writer ----------------------------------------------- #

    async def apply_verdict(
        self,
        stable_job_id: str,
        verdict: Verdict,
        *,
        next_check_at: datetime,
        now: datetime | None = None,
    ) -> VerdictApplied:
        moment = now or datetime.now(UTC)

        async with self._pool.acquire() as conn, conn.transaction():
            job_key = await conn.fetchval(
                "SELECT job_key FROM listing_liveness WHERE stable_job_id = $1", stable_job_id
            )
            if job_key is None:
                raise KeyError(f"unknown listing {stable_job_id!r}")

            # Serialise rollups for this job.  Two workers probing two listings
            # of the same job would otherwise both read the pre-state, both
            # decide, and the later write would silently discard the other's
            # evidence.  One row lock, held for the length of this transaction.
            await conn.fetchval("SELECT 1 FROM job WHERE job_key = $1 FOR UPDATE", job_key)

            before = await conn.fetchval(
                "SELECT state FROM job_liveness WHERE job_key = $1", job_key
            )

            await self._write_listing(conn, stable_job_id, verdict, next_check_at, moment)
            rolled = await self._decide(conn, job_key, moment)
            await self._write_probe_log(conn, stable_job_id, verdict)

        return _applied(job_key, before, rolled)

    async def reroll(self, job_key: str, *, now: datetime | None = None) -> VerdictApplied:
        """Re-decide from what is already stored.  Same transaction shape as
        `apply_verdict` without the listing write and the probe log, because
        nothing was observed — only counted."""
        moment = now or datetime.now(UTC)
        async with self._pool.acquire() as conn, conn.transaction():
            exists = await conn.fetchval("SELECT 1 FROM job WHERE job_key = $1 FOR UPDATE", job_key)
            if exists is None:
                raise KeyError(f"unknown job {job_key!r}")
            before = await conn.fetchval(
                "SELECT state FROM job_liveness WHERE job_key = $1", job_key
            )
            rolled = await self._decide(conn, job_key, moment)
        return _applied(job_key, before, rolled)

    async def _decide(self, conn: asyncpg.Connection, job_key: str, moment: datetime) -> JobVerdict:
        """Roll up and store.  The half `apply_verdict` and `reroll` share, so
        a verdict reached by counting reports is reached by the same rules as
        one reached by probing."""
        observations = await self._observations(conn, job_key)
        reports = await conn.fetchval(
            "SELECT count(*) FROM user_report WHERE job_key = $1", job_key
        )
        rolled = roll_up(observations, now=moment, user_reports=reports or 0)
        await self._write_job_verdict(conn, job_key, rolled, moment)
        return rolled

    @staticmethod
    async def _write_listing(
        conn: asyncpg.Connection,
        stable_job_id: str,
        verdict: Verdict,
        next_check_at: datetime,
        moment: datetime,
    ) -> None:
        """One UPDATE, including the bookkeeping that must not be policy.

        `consecutive_fail` counts up on a failed probe and resets on any
        answer.  It is mechanical, so it lives here; what to *do* once it is
        high is the scheduler's decision and lives in Part 5.
        """
        await conn.execute(
            """
            UPDATE listing_liveness SET
                -- Cast explicitly: $2 is both assigned to a SMALLINT column
                -- and compared against an integer literal below, and Postgres
                -- will not deduce one type for both.
                state            = $2::smallint,
                evidence         = $3::smallint,
                confidence       = $4,
                last_checked_at  = $5,
                next_check_at    = $6,
                check_count      = check_count + 1,
                consecutive_fail = CASE WHEN $7 THEN consecutive_fail + 1 ELSE 0 END,
                closed_at        = CASE
                                       WHEN $2::smallint = 1 THEN COALESCE(closed_at, $5)
                                       ELSE NULL
                                   END,
                etag             = COALESCE($8, etag),
                last_modified    = COALESCE($9, last_modified)
            WHERE stable_job_id = $1
            """,
            stable_job_id,
            int(verdict.state),
            int(verdict.kind),
            verdict.confidence,
            verdict.observed_at,
            next_check_at,
            verdict.is_failure,
            verdict.detail.get("etag"),
            verdict.detail.get("last_modified"),
        )
        # moment is the transaction's clock; observed_at is the probe's. They
        # differ by the time the probe took, and the listing records the probe's.
        del moment

    @staticmethod
    async def _observations(conn: asyncpg.Connection, job_key: str) -> list[ListingObservation]:
        """Every listing of this job, reduced to what the rollup needs.

        `ttl_s` is the scheduler's own recheck interval for that listing, not a
        global constant.  That is the right horizon by construction: if the
        scheduler decided this listing should be looked at again in two hours,
        then an observation older than two hours is, by its own judgement, no
        longer something to stand behind.
        """
        rows = await conn.fetch(
            """
            SELECT l.stable_job_id,
                   sp.source_class,
                   l.state,
                   l.evidence,
                   l.last_checked_at,
                   l.closed_at,
                   GREATEST(1, LEAST(sp.max_ttl_s, COALESCE(
                       EXTRACT(EPOCH FROM (l.next_check_at - l.last_checked_at))::int,
                       sp.max_ttl_s
                   ))) AS ttl_s
            FROM listing_liveness l
            JOIN source_policy sp ON sp.source = l.source
            WHERE l.job_key = $1
            """,
            job_key,
        )
        return [
            ListingObservation(
                stable_job_id=row["stable_job_id"],
                source_class=SourceClass(row["source_class"]),
                state=Liveness(row["state"]),
                kind=ProbeKind(row["evidence"]),
                ttl_s=row["ttl_s"],
                last_checked_at=row["last_checked_at"],
                closed_at=row["closed_at"],
            )
            for row in rows
        ]

    @staticmethod
    async def _write_job_verdict(
        conn: asyncpg.Connection, job_key: str, rolled: JobVerdict, moment: datetime
    ) -> None:
        await conn.execute(
            """
            INSERT INTO job_liveness (job_key, state, closed_at, decided_by,
                                      decided_by_listing, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (job_key) DO UPDATE SET
                state              = EXCLUDED.state,
                closed_at          = EXCLUDED.closed_at,
                decided_by         = EXCLUDED.decided_by,
                decided_by_listing = EXCLUDED.decided_by_listing,
                updated_at         = EXCLUDED.updated_at
            """,
            job_key,
            int(rolled.state),
            rolled.closed_at,
            int(rolled.rule),
            rolled.decided_by,
            moment,
        )

    @staticmethod
    async def _write_probe_log(
        conn: asyncpg.Connection, stable_job_id: str, verdict: Verdict
    ) -> None:
        """Append-only evidence.

        `final_url` is a column rather than a local variable because soft-404
        detection is a comparison between the URL asked for and the URL
        arrived at, and when a removal is disputed that comparison is the whole
        argument (§6).
        """
        detail = verdict.detail
        await conn.execute(
            """
            INSERT INTO probe_log (stable_job_id, probed_at, probe_kind, outcome,
                                   http_status, final_url, latency_ms, error)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            stable_job_id,
            verdict.observed_at,
            int(verdict.kind),
            int(verdict.state),
            detail.get("http_status"),
            detail.get("final_url"),
            detail.get("latency_ms"),
            detail.get("error"),
        )

    # -- scheduling ------------------------------------------------------ #

    async def claim_due(
        self, source: str, *, limit: int, lease_s: int, now: datetime | None = None
    ) -> list[Claim]:
        """Claim due listings, highest expected harm first.

        One statement.  `FOR UPDATE SKIP LOCKED` picks rows no other worker
        holds, and the same statement pushes `next_check_at` out by the lease,
        so the batch stays claimed after the transaction ends.  Without the
        lease the rows become due again the instant the lock is released and
        every worker fights over the same head of the queue.

        The batch comes back in priority order, not in whatever order the
        update touched the rows, because the sweeper stops partway through
        when the quota runs out and the tail is what it drops.

        A worker that dies mid-batch loses nothing permanently: the lease
        expires and the listings become due again.  That is at-least-once
        probing, which is the safe direction — probing twice costs a request,
        skipping costs a user a dead application.
        """
        moment = now or datetime.now(UTC)
        rows = await self._pool.fetch(
            f"""
            WITH claimed AS (
                SELECT stable_job_id
                FROM listing_liveness
                WHERE state <> 1
                  AND source = $1
                  AND next_check_at <= $2
                ORDER BY {_PRIORITY_SQL} DESC, next_check_at
                LIMIT $3
                FOR UPDATE SKIP LOCKED
            ),
            leased AS (
                UPDATE listing_liveness l
                SET next_check_at = $2 + make_interval(secs => $4)
                FROM claimed c
                WHERE l.stable_job_id = c.stable_job_id
                RETURNING l.stable_job_id, l.job_key, l.source, l.apply_url,
                          l.ats_board, l.ats_req_id, l.etag, l.last_modified,
                          l.impressions, l.consecutive_fail, l.state,
                          l.last_checked_at
            )
            -- The CTE above picks the right rows but RETURNING yields them in
            -- whatever order the update happened to touch them, and the order
            -- is load-bearing: the sweeper stops mid-batch when the quota runs
            -- out (§7), so whatever comes back last is what goes unprobed.
            -- Sorting here is what makes "highest expected harm first" true of
            -- the batch and not only of the selection.
            SELECT leased.stable_job_id, leased.job_key, leased.source,
                   leased.apply_url, leased.ats_board, leased.ats_req_id,
                   leased.etag, leased.last_modified, leased.impressions,
                   leased.consecutive_fail, leased.state, leased.last_checked_at,
                   sp.source_class
            FROM leased
            LEFT JOIN source_policy sp ON sp.source = leased.source
            ORDER BY {
                _PRIORITY_SQL.replace("last_checked_at", "leased.last_checked_at").replace(
                    "impressions", "leased.impressions"
                )
            } DESC,
                     leased.stable_job_id
            """,
            source,
            moment,
            limit,
            float(lease_s),
        )
        return [_claim_from(row) for row in rows]

    _CLAIM_COLUMNS = """
        l.stable_job_id, l.job_key, l.source, l.apply_url, l.ats_board,
        l.ats_req_id, l.etag, l.last_modified, l.impressions,
        l.consecutive_fail, l.state, l.last_checked_at,
        (SELECT sp.source_class FROM source_policy sp WHERE sp.source = l.source)
            AS source_class
    """

    async def claim(self, stable_job_id: str) -> Claim | None:
        row = await self._pool.fetchrow(
            f"SELECT {self._CLAIM_COLUMNS} FROM listing_liveness l WHERE l.stable_job_id = $1",
            stable_job_id,
        )
        return None if row is None else _claim_from(row)

    async def metrics(self, *, now: datetime | None = None) -> StoreMetrics:
        """§10's rows, in one round trip.

        One `fetchrow` with subqueries rather than six statements, because a
        metrics endpoint that costs six round trips is one somebody turns the
        scrape interval down on.
        """
        moment = now or datetime.now(UTC)
        row = await self._pool.fetchrow(
            """
            SELECT
              (SELECT count(*) FROM job)                                AS jobs_total,
              (SELECT count(*) FROM listing_liveness)                   AS listings_total,
              (SELECT count(*) FROM job_liveness WHERE state = 0)       AS jobs_open,
              (SELECT count(*) FROM job_liveness WHERE state = 1)       AS jobs_closed,
              -- Uncertain is every job we cannot vouch for, which includes
              -- those with no `job_liveness` row at all: a job whose listings
              -- were never probed has produced no evidence, and no evidence
              -- is the definition of UNCERTAIN (§4.3), not a reason to leave
              -- it out of the count. Counting only the rows that exist made
              -- `jobs_by_state` sum to less than `jobs_total` and understated
              -- uncertainty -- the one direction a liveness metric must never
              -- round in its own favour.
              (SELECT count(*) FROM job j LEFT JOIN job_liveness jl USING (job_key)
                WHERE jl.state = 2 OR jl.job_key IS NULL)                AS jobs_uncertain,
              (SELECT count(*) FROM listing_liveness
                WHERE state <> 1 AND next_check_at < $1)                AS overdue,
              (SELECT coalesce(percentile_cont(0.95) WITHIN GROUP (
                        ORDER BY extract(epoch FROM ($1 - next_check_at))), 0)
                 FROM listing_liveness
                WHERE state <> 1 AND next_check_at < $1)                AS lag_p95,
              -- Expected stale-impression rate, computed from the schedule
              -- actually in the table rather than from the sim's assumptions:
              -- sum(imp * lambda * T / 2) / sum(imp), with lambda and T per
              -- source (§4.4) and T the interval this listing is really on.
              (SELECT coalesce(
                        sum(l.impressions * sp.lambda_per_day
                            * extract(epoch FROM (l.next_check_at - l.last_checked_at))
                            / 86400.0 / 2.0)
                        / nullif(sum(l.impressions), 0), 0)
                 FROM listing_liveness l
                 JOIN source_policy sp ON sp.source = l.source
                WHERE l.state = 0 AND l.last_checked_at IS NOT NULL)    AS stale_rate
            """,
            moment,
        )
        spend = await self._pool.fetch(
            """
            SELECT l.source, count(*) AS n,
                   max(sp.daily_limit) AS daily_limit
            FROM probe_log p
            JOIN listing_liveness l USING (stable_job_id)
            LEFT JOIN source_policy sp ON sp.source = l.source
            -- $1 is cast explicitly: asyncpg sends it untyped and Postgres
            -- cannot resolve `unknown - interval` on its own.
            WHERE p.probed_at > $1::timestamptz - interval '1 day'
            GROUP BY l.source ORDER BY l.source
            """,
            moment,
        )
        provenance = await self._pool.fetch(
            "SELECT decided_by, count(*) AS n FROM job_liveness "
            "GROUP BY decided_by ORDER BY decided_by"
        )
        lag = await self._pool.fetchrow(
            """
            WITH closed AS (
                SELECT stable_job_id,
                       min(probed_at) FILTER (WHERE outcome = 1)  AS shut,
                       max(probed_at) FILTER (WHERE outcome = 0)  AS last_open
                FROM probe_log
                GROUP BY stable_job_id
            )
            SELECT coalesce(percentile_cont(0.5) WITHIN GROUP (
                     ORDER BY extract(epoch FROM (shut - last_open))), 0) AS p50,
                   coalesce(percentile_cont(0.95) WITHIN GROUP (
                     ORDER BY extract(epoch FROM (shut - last_open))), 0) AS p95
            FROM closed
            WHERE shut IS NOT NULL AND last_open IS NOT NULL AND shut > last_open
            """
        )
        decided = row["jobs_open"] + row["jobs_closed"]
        return StoreMetrics(
            jobs_total=row["jobs_total"],
            jobs_by_state={
                "open": row["jobs_open"],
                "closed": row["jobs_closed"],
                "uncertain": row["jobs_uncertain"],
            },
            listings_total=row["listings_total"],
            verdict_coverage=decided / row["jobs_total"] if row["jobs_total"] else 0.0,
            overdue_listings=row["overdue"],
            sweeper_lag_s_p95=float(row["lag_p95"]),
            probes_24h_by_source={r["source"]: r["n"] for r in spend},
            expected_stale_impression_rate=float(row["stale_rate"]),
            quota_utilisation={
                r["source"]: r["n"] / r["daily_limit"] for r in spend if r["daily_limit"]
            },
            verdicts_by_rule={RollupRule(r["decided_by"]).name.lower(): r["n"] for r in provenance},
            closure_detection_lag_s_p50=float(lag["p50"]),
            closure_detection_lag_s_p95=float(lag["p95"]),
        )

    async def deck(self, deck_id: str) -> list[DeckItem]:
        rows = await self._pool.fetch(
            "SELECT job_key, rank, is_reserve FROM deck_item WHERE deck_id = $1 ORDER BY rank",
            deck_id,
        )
        return [
            DeckItem(job_key=r["job_key"], rank=r["rank"], is_reserve=r["is_reserve"]) for r in rows
        ]

    async def source_policies(self) -> list[SourcePolicy]:
        rows = await self._pool.fetch(
            """
            SELECT source, source_class, rps_limit, daily_limit, lambda_per_day,
                   min_ttl_s, max_ttl_s, enabled
            FROM source_policy
            ORDER BY source
            """
        )
        return [
            SourcePolicy(
                source=row["source"],
                source_class=SourceClass(row["source_class"]),
                rps_limit=row["rps_limit"],
                daily_limit=row["daily_limit"],
                lambda_per_day=row["lambda_per_day"],
                min_ttl_s=row["min_ttl_s"],
                max_ttl_s=row["max_ttl_s"],
                enabled=row["enabled"],
            )
            for row in rows
        ]

    async def impressions_for(self, source: str, *, limit: int = 100_000) -> list[float]:
        """Popularity for one source's live listings, most popular first.

        `state <> 1` uses the same partial index the claim query does: closed
        listings are not rescheduled, so they are not part of the distribution
        the budget is allocated across.
        """
        rows = await self._pool.fetch(
            """
            SELECT impressions FROM listing_liveness
            WHERE source = $1 AND state <> 1
            ORDER BY impressions DESC
            LIMIT $2
            """,
            source,
            limit,
        )
        return [float(row["impressions"]) for row in rows]

    async def bump_impressions(self, counts: Mapping[str, int]) -> None:
        if not counts:
            return
        await self._pool.execute(
            """
            UPDATE listing_liveness l
            SET impressions = l.impressions + c.n
            FROM (SELECT unnest($1::text[]) AS job_key, unnest($2::int[]) AS n) c
            WHERE l.job_key = c.job_key
            """,
            list(counts.keys()),
            list(counts.values()),
        )

    # -- reads ----------------------------------------------------------- #

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        if not job_keys:
            return set()
        rows = await self._pool.fetch(
            "SELECT job_key FROM job_liveness WHERE state = 1 AND job_key = ANY($1::text[])",
            list(job_keys),
        )
        return {row["job_key"] for row in rows}

    async def job_verdict(self, job_key: str) -> JobVerdict | None:
        row = await self._pool.fetchrow(
            """
            SELECT state, closed_at, decided_by, decided_by_listing
            FROM job_liveness WHERE job_key = $1
            """,
            job_key,
        )
        if row is None:
            return None
        return JobVerdict(
            state=Liveness(row["state"]),
            rule=RollupRule(row["decided_by"]),
            decided_by=row["decided_by_listing"],
            closed_at=row["closed_at"],
        )

    async def record_user_report(self, job_key: str, user_id: str) -> int:
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO user_report (job_key, user_id) VALUES ($1, $2)
                ON CONFLICT (job_key, user_id) DO NOTHING
                """,
                job_key,
                user_id,
            )
            return await conn.fetchval(
                "SELECT count(*) FROM user_report WHERE job_key = $1", job_key
            )

    async def verdicts_changed_since(
        self, watermark: datetime, *, limit: int = 1000
    ) -> list[tuple[str, Liveness, datetime]]:
        rows = await self._pool.fetch(
            """
            SELECT job_key, state, updated_at
            FROM job_liveness
            WHERE updated_at > $1
            ORDER BY updated_at
            LIMIT $2
            """,
            watermark,
            limit,
        )
        return [(r["job_key"], Liveness(r["state"]), r["updated_at"]) for r in rows]

    async def closed_job_keys(self) -> list[str]:
        rows = await self._pool.fetch("SELECT job_key FROM job_liveness WHERE state = 1")
        return [row["job_key"] for row in rows]


def _claim_from(row: asyncpg.Record) -> Claim:
    """One place that turns a `listing_liveness` row into a `Claim`.

    Both reads go through it — the batch claim and preflight's single-row one
    — so the two cannot drift into disagreeing about what a claim contains.
    """
    return Claim(
        listing=Listing(
            stable_job_id=row["stable_job_id"],
            job_key=row["job_key"],
            source=row["source"],
            source_class=SourceClass(row["source_class"]),
            apply_url=row["apply_url"],
            ats_board=row["ats_board"],
            ats_req_id=row["ats_req_id"],
            etag=row["etag"],
            last_modified=row["last_modified"],
        ),
        impressions=row["impressions"],
        consecutive_fail=row["consecutive_fail"],
        state=Liveness(row["state"]),
        last_checked_at=row["last_checked_at"],
    )


def _applied(job_key: str, before: int | None, rolled: JobVerdict) -> VerdictApplied:
    previous = Liveness(before) if before is not None else Liveness.UNCERTAIN
    return VerdictApplied(
        job_key=job_key,
        before=previous,
        after=rolled,
        changed=before is None or previous is not rolled.state,
    )
