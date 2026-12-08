"""Command line entry point.

`liveness config` prints the resolved configuration with the provenance of every
number.  It exists for one reason: the largest risk in defending this design is
quoting an assumed figure as though it were measured.  One command separates
them.

argparse rather than click/typer — the CLI has two commands and adding a
dependency for that is the kind of thing build plan §4 lists as not a part.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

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
    return 2  # pragma: no cover - argparse rejects anything else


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
