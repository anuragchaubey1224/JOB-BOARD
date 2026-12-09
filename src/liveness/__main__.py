"""Command line entry point.

`liveness config` prints the resolved configuration with the provenance of every
number.  It exists for one reason: the largest risk in defending this design is
quoting an assumed figure as though it were measured.  One command separates
them.

argparse rather than click/typer — adding a dependency for this is the kind of
thing the build plan lists as not a part.
"""

from __future__ import annotations

import argparse
import asyncio
import pathlib
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from liveness.config import (
    Provenance,
    Scope,
    Settings,
    assumed_fields,
    field_provenance,
    fields_with_scope,
    load_settings,
)

_GROUPS = ("scale", "hazard", "budget", "freshness", "probe", "store")

_SECRETISH = ("dsn", "url", "password", "token")


def _render(value: object) -> str:
    if isinstance(value, float):
        return f"{value:,.4g}"
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    if value is None:
        return "never"
    return str(value)


def _mask(name: str, value: object) -> str:
    """Keep credentials out of terminal output and screen shares."""
    text = _render(value)
    if any(token in name for token in _SECRETISH) and "@" in text:
        scheme, _, rest = text.partition("://")
        return f"{scheme}://***@{rest.split('@', 1)[1]}"
    return text


def print_config(settings: Settings, *, stream=sys.stdout) -> None:
    def w(line: str = "") -> None:
        print(line, file=stream)

    w(f"liveness {settings.env}  ·  log {settings.log_level}")
    w()

    for group_name in _GROUPS:
        group = getattr(settings, group_name)
        w(group_name)
        for row in field_provenance(group):
            marker = {"ASSUMED": "~", "MEASURED": "=", "CHOSEN": "·"}.get(row.provenance, " ")
            w(
                f"  {marker} {row.name:<26} {_mask(row.name, row.value):>14}   "
                f"{row.provenance:<9} {row.scope:<11} {row.why}"
            )
            if row.ref:
                w(f"    {'':<26} {'':>14}   {'':<9} {'':<11} -> {row.ref}")
        w()

    w("derived")
    derived = [
        ("reserve_per_deck", settings.scale.reserve_per_deck, "spare items behind the visible ten"),
        (
            "impressions_per_day",
            settings.scale.impressions_per_day,
            "what verify-on-view would cost",
        ),
        ("user_job_pairs_per_day", settings.scale.user_job_pairs_per_day, "chances to apply"),
        ("clicks_per_day", settings.scale.clicks_per_day, "what preflight actually costs"),
        (
            "users_per_job",
            settings.scale.users_per_job,
            "deck overlap; cost scales with its inverse",
        ),
        ("median_lifetime_days", settings.hazard.median_lifetime_days, "implied by lambda"),
        ("probes_per_day", settings.budget.probes_per_day, "sweeper allowance"),
        ("flat_sweep_rps", settings.flat_sweep_rps, "baseline: every job once a day, flat"),
        ("preflight_rps", settings.preflight_rps, "click-time probe rate"),
        (
            "board_load_verification_rps",
            settings.board_load_verification_rps,
            "the rejected alternative: verify at board load",
        ),
        ("preflight_advantage", settings.preflight_advantage, "times cheaper — §5.5 claims ~40x"),
    ]
    for name, value, why in derived:
        w(f"    {name:<28} {_render(value):>14}   {'DERIVED':<9} {'':<11} {why}")
    w()

    per_source = fields_with_scope(settings, Scope.PER_SOURCE)
    if per_source:
        w(f"{len(per_source)} values are PER_SOURCE seeds. What is set here is what a source")
        w("inherits on its first day; a source_policy row overrides it, and changing")
        w("one there needs no deploy (architecture.md §4.4):")
        for name in per_source:
            w(f"    > {name}")
        w()

    sizing = fields_with_scope(settings, Scope.SIZING)
    if sizing:
        w(f"{len(sizing)} values are SIZING and never execute. They feed the cost model")
        w("and the simulator only — if every one were wrong, no user would be shown a")
        w("closed job; the probe budget would just be misallocated:")
        for name in sizing:
            w(f"    # {name}")
        w()

    assumed = assumed_fields(settings)
    if assumed:
        w(f"{len(assumed)} values are {Provenance.ASSUMED.value}, and every figure derived from")
        w("them moves with them:")
        for name in assumed:
            w(f"    ~ {name}")
        w()
        w("lambda_per_day is the one that matters most — it is linear in every")
        w("stale-impression figure in architecture.md §7.2.  Open item #1.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="liveness", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("config", help="print resolved configuration with provenance")
    sub.add_parser("migrate", help="apply pending database migrations")
    sub.add_parser("sim", help="recompute architecture.md §7.2 from the config")
    sub.add_parser("demo", help="clean database to working demonstration, offline")
    sub.add_parser("metrics", help="print the §10 table")
    hazard = sub.add_parser("fit-hazard", help="fit lambda per source from probe_log")
    hazard.add_argument(
        "--write",
        action="store_true",
        help="write trustworthy fits back to source_policy (asks for nothing; "
        "a fit below the evidence threshold is never written)",
    )
    ingest_cmd = sub.add_parser("ingest", help="load a delivered payload")
    ingest_cmd.add_argument("path", help="path to a delivery JSON file")
    sweep = sub.add_parser("sweep", help="run one sweep cycle")
    sweep.add_argument("--limit", type=int, default=200)

    args = parser.parse_args(argv)
    if args.command == "config":
        print_config(load_settings())
        return 0
    if args.command == "sim":
        from liveness.sim.study import render, run

        settings = load_settings()
        print("\n".join(render(run(settings), settings)))
        return 0
    if args.command == "migrate":
        return asyncio.run(_migrate())
    if args.command == "demo":
        from liveness.demo import run

        print("\n".join(asyncio.run(run(load_settings()))))
        return 0
    if args.command == "metrics":
        return asyncio.run(_metrics())
    if args.command == "fit-hazard":
        return asyncio.run(_fit_hazard(write=args.write))
    if args.command == "ingest":
        return asyncio.run(_ingest(args.path))
    if args.command == "sweep":
        return asyncio.run(_sweep(limit=args.limit))
    return 2  # pragma: no cover - argparse rejects anything else


@asynccontextmanager
async def _opened():
    """The CLI's composition root, shared by every command that needs a store.

    The API has its own in `api/runtime.py`; two processes, two roots, and
    `test_only_the_composition_root_opens_a_connection` names both.
    """
    from liveness.store.pg import PostgresLivenessStore, connect

    settings = load_settings()
    pool = await connect(settings.store.postgres_dsn, min_size=1, max_size=4)
    try:
        yield settings, PostgresLivenessStore(pool), pool
    finally:
        await pool.close()


async def _metrics() -> int:
    async with _opened() as (_settings, store, _pool):
        m = await store.metrics()
    print(f"  jobs                     {m.jobs_total}")
    print(f"  listings                 {m.listings_total}")
    print(f"  verdict coverage         {m.verdict_coverage:.1%}")
    print(
        f"  stale-impression rate    {m.expected_stale_impression_rate:.6f}"
        f"   ({m.expected_stale_impression_rate * 1e6:,.0f} per million, expected)"
    )
    print(f"  overdue listings         {m.overdue_listings}")
    print(f"  sweeper lag p95          {m.sweeper_lag_s_p95:,.0f}s")
    print(f"  closure detection p50    {m.closure_detection_lag_s_p50:,.0f}s")
    print(f"  closure detection p95    {m.closure_detection_lag_s_p95:,.0f}s")
    print(f"  probes (24h)             {dict(m.probes_24h_by_source)}")
    print(
        f"  quota utilisation        { {k: round(v, 4) for k, v in m.quota_utilisation.items()} }"
    )
    print(f"  verdict provenance       {dict(m.verdicts_by_rule)}")
    print()
    print("  false_close_rate is absent: measuring it needs ground truth about")
    print("  jobs we declared closed, which nobody has (§10).")
    return 0


async def _fit_hazard(*, write: bool) -> int:
    from liveness.metrics.hazard import fit, render

    async with _opened() as (_settings, store, _pool):
        exposure = await store.hazard_exposure()
        policies = {p.source: p for p in await store.source_policies()}
        fits = [
            fit(
                source,
                closures=c,
                exposure_days=d,
                seed=policies[source].lambda_per_day if source in policies else 0.02,
            )
            for source, (c, d) in exposure.items()
        ]
        print("\n".join(render(fits)))

        if not write:
            print("  (nothing written — pass --write to update source_policy)")
            return 0

        written = []
        for f in fits:
            if not f.trustworthy or f.source not in policies:
                continue
            p = policies[f.source]
            await store.upsert_source_policy(
                f.source,
                source_class=p.source_class,
                rps_limit=p.rps_limit,
                daily_limit=p.daily_limit,
                lambda_per_day=f.recommended,
                min_ttl_s=p.min_ttl_s,
                max_ttl_s=p.max_ttl_s,
            )
            written.append(f"{f.source}={f.recommended:.4f}")
    print(f"  wrote: {', '.join(written) if written else 'nothing met the threshold'}")
    return 0


async def _ingest(path: str) -> int:
    import json

    from liveness.adapters.ingest import ingest

    payload = json.loads(pathlib.Path(path).read_text())
    async with _opened() as (_settings, store, _pool):
        await store.migrate()
        report = await ingest(store, payload, now=datetime.now(UTC))
    print(f"  {report.listings} listings -> {report.jobs} jobs ({report.collapsed_jobs} collapsed)")
    if report.sources_created:
        print(f"  seeded source_policy for: {', '.join(report.sources_created)}")
    for stable_job_id, reason in report.rejected:
        print(f"  REJECTED {stable_job_id}: {reason}")
    return 0


async def _sweep(*, limit: int) -> int:
    """A real sweep against the real network, one cycle.

    `demo` is the offline one; this is deliberately not, because a command
    that claims to sweep and silently talks to nobody would be worse than no
    command at all.
    """
    import httpx

    from liveness.probes.http import HttpxFetcher
    from liveness.store.redis_cache import RedisLivenessCache
    from liveness.store.writer import LivenessWriter
    from liveness.sweeper.sweeper import Sweeper

    async with _opened() as (settings, store, _pool):
        from redis.asyncio import Redis

        redis = Redis.from_url(settings.store.redis_url, decode_responses=True)
        client = httpx.AsyncClient(timeout=settings.probe.timeout_s)
        try:
            writer = LivenessWriter(store, RedisLivenessCache(redis))
            results = await Sweeper(store, writer, HttpxFetcher(client)).run_cycle(limit=limit)
        finally:
            await client.aclose()
            await redis.aclose()

    for r in results:
        print(
            f"  {r.source:<24} claimed={r.claimed:<4} requests={r.requests:<4} "
            f"closed={r.closed:<4} failures={r.failures}"
        )
    print(f"  total requests: {sum(r.requests for r in results)}")
    return 0


async def _migrate() -> int:
    """The composition root for migrations: read config here, hand the store a
    pool, and let it know nothing about where the pool came from."""
    from liveness.store.pg import PostgresLivenessStore, connect

    settings = load_settings()
    pool = await connect(settings.store.postgres_dsn, min_size=1, max_size=2)
    try:
        applied = await PostgresLivenessStore(pool).migrate()
    finally:
        await pool.close()

    if applied:
        print("applied: " + ", ".join(applied))
    else:
        print("schema up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
