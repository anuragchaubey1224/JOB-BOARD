"""One command, clean checkout to working demonstration.

**The network is stubbed, and that is a decision rather than a shortcut.** A
demo that really probed `linkedin.com` and three ATS boards would be slow,
non-reproducible, and rude to hosts that never agreed to be part of anyone's
README. Everything else is the real system: the real Postgres schema, the real
adapter, the real scheduler, the real sweeper claiming with `SKIP LOCKED`, the
real rollup, the real Redis-backed gate. Only `Fetcher.get` is replaced, which
is the one seam the whole design was built to keep swappable.

What the run shows, in order:

1. **ingest** — a delivered payload becomes jobs and listings, with the
   duplicate pair collapsing to one job (§4.1).
2. **sweep** — one feed read verifies three Greenhouse requisitions, and a
   404 closes a listing (§6).
3. **R2** — the close removes the job from a deck without touching per-user
   state, and the gate answers from Redis (§5.1).
4. **preflight** — a click on a job that died since the sweep is caught
   synchronously, before the user applies (§5.6).
5. **report** — two users who could not apply close a job with no probe at
   all (§4.3 rule 2).
6. **metrics and the hazard fit** — §10, including the `λ` that §10 says must
   stop being an assumption.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

from liveness.adapters.ingest import ingest
from liveness.config import ScaleSettings, Settings, load_settings
from liveness.domain.models import DeckItem
from liveness.gate.gate import LivenessGate
from liveness.metrics.hazard import fit, render
from liveness.preflight.service import PreflightService
from liveness.probes.http import Response
from liveness.sim.workload import zipf_impressions
from liveness.store.pg import PostgresLivenessStore, connect
from liveness.store.writer import LivenessWriter
from liveness.sweeper.sweeper import Sweeper

DELIVERY = pathlib.Path(__file__).resolve().parents[2] / "examples" / "delivery.json"

#: The one seam that is faked. Each entry is what the host would have said.
#: Greenhouse's board lists two of the three requisitions we hold, so the
#: third is closed by **absence** — the Tier-A mechanism, demonstrated rather
#: than described.
SCRIPT: Mapping[str, Response] = {
    "https://boards-api.greenhouse.io/v1/boards/northwind/jobs": Response(
        status=200,
        final_url="https://boards-api.greenhouse.io/v1/boards/northwind/jobs",
        text=json.dumps({"jobs": [{"id": 7723230001}, {"id": 7723230002}]}),
    ),
    "https://api.lever.co/v0/postings/brightwave?mode=json": Response(
        status=200,
        final_url="https://api.lever.co/v0/postings/brightwave?mode=json",
        text=json.dumps([{"id": "993a3ed3-3014-432f-b0f4-28d300d58d9a"}]),
    ),
    "https://api.ashbyhq.com/posting-api/job-board/pinecrest": Response(
        status=200,
        final_url="https://api.ashbyhq.com/posting-api/job-board/pinecrest",
        text=json.dumps(
            {"jobs": [{"id": "9bb335d1-9f05-4034-aee9-e62a9b3dcf97", "isListed": True}]}
        ),
    ),
}

OPEN_PAGE = (
    "<html><head><title>Apply</title></head><body>"
    "<h1>Software Engineer</h1><button>Apply now</button></body></html>"
)
GONE_PAGE = (
    "<html><head><title>Job not found</title></head><body>"
    "<h1>This position is no longer accepting applications</h1></body></html>"
)

#: Listings the scripted hosts report as dead. One per tier, so the demo
#: exercises a 404, a soft-404 and absence-from-feed.
DEAD = {"https://www.linkedin.com/jobs/view/4400000002/"}


class ScriptedHosts:
    """A `Fetcher` that answers from `SCRIPT`, 404s anything in `DEAD`, and
    serves an ordinary apply page for everything else."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self._overrides: dict[str, Response] = {}

    def kill(self, url: str) -> None:
        """Make a URL start reporting closed — used to show preflight catching
        a job that died *after* the sweep saw it open."""
        self._overrides[url] = Response(status=404, final_url=url, text=GONE_PAGE)

    async def get(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> Response:
        self.requests.append(url)
        if url in self._overrides:
            return self._overrides[url]
        if url in SCRIPT:
            return SCRIPT[url]
        if url in DEAD:
            return Response(status=404, final_url=url, text=GONE_PAGE)
        return Response(status=200, final_url=url, text=OPEN_PAGE)


def _rule(title: str) -> list[str]:
    return ["", f"  {title}", f"  {'=' * len(title)}"]


async def run(settings: Settings | None = None) -> list[str]:
    """Run the whole pipeline and return the transcript.

    Returns lines rather than printing them so the demo is testable: an
    integration test asserts on what it claims, which is the only way a README
    stays true.
    """
    resolved = settings or load_settings()
    out: list[str] = []
    now = datetime.now(UTC)

    pool = await connect(resolved.store.postgres_dsn)
    from redis.asyncio import Redis

    from liveness.store.redis_cache import RedisLivenessCache

    redis = Redis.from_url(resolved.store.redis_url, decode_responses=True)
    cache = RedisLivenessCache(redis)
    store = PostgresLivenessStore(pool)

    try:
        await store.migrate()
        await _reset(pool, redis)

        writer = LivenessWriter(store, cache)
        hosts = ScriptedHosts()

        # ---------------------------------------------------------- 1. ingest
        payload = json.loads(DELIVERY.read_text())
        report = await ingest(store, payload, now=now)
        out += _rule("1 · ingest — a delivered payload becomes jobs and listings")
        out += [
            "",
            f"    {report.listings} listings  ->  {report.jobs} jobs"
            f"   ({report.collapsed_jobs} collapsed as duplicates)",
            f"    sources discovered and seeded: {len(report.sources_created)}",
            f"    rejected: {len(report.rejected)}",
            "",
            "    The collapse is the point. One employer arrived twice — once as",
            "    'acmerobotics' with a domain, once as 'acme robotics global pvt ltd'",
            "    without one — and both listings now hang off a single job_key, so",
            "    closing it closes both (§4.1, R2).",
        ]
        out += await _classification_table(pool)
        out += await _seed_impressions(pool)

        # ----------------------------------------------------------- 2. sweep
        out += _rule("2 · sweep — verify what is due, cheapest evidence first")
        sweeper = Sweeper(store, writer, hosts, jitter=lambda: 0.5)
        results = await sweeper.run_cycle(now=now)
        total = sum(r.requests for r in results)
        out += [
            "",
            f"    {total} HTTP requests verified {sum(r.claimed for r in results)} listings",
            f"    verdicts written: {sum(r.verdicts for r in results)}"
            f"   state changes: {sum(r.changed for r in results)}"
            f"   closed: {sum(len(r.closed) for r in results)}",
            "",
        ]
        out += await _feed_batching_note(pool, sum(r.feed_reads for r in results))

        # -------------------------------------------------------------- 3. R2
        out += _rule("3 · the gate — one write removes a job for every user")
        await writer.rebuild_cache()
        # The same `jobs_shown` the API uses. Hardcoding 5 here while the
        # API read 10 from config made `make demo` and `curl /deck/demo-1`
        # disagree about `short`, which is the kind of discrepancy that eats
        # ten minutes of a conversation.
        deck = await _deck(pool, resolved.scale)
        await _persist_deck(pool, deck)
        gate = LivenessGate(cache, store, jobs_shown=resolved.scale.jobs_shown)
        gated = await gate.filter_deck(deck)
        out += [
            "",
            f"    deck of {len(deck)} ({sum(1 for d in deck if d.is_reserve)} reserve),"
            f" ranked by impressions  ->  {len(gated.items)} shown",
            f"    removed as closed: {len(gated.removed)}"
            f"   promoted from reserve: {sum(1 for i in gated.items if i.promoted)}",
            f"    answered from: {gated.source.value}   verified: {gated.verified}",
            "",
            "      "
            + "  ".join((i.job_key[:8] + ("*" if i.promoted else "")) for i in gated.items),
            "",
            "    No per-user state was touched. The same write hides a job from one",
            "    deck or a hundred thousand at identical cost (§5.1).",
        ]

        # ------------------------------------------------------- 4. preflight
        out += _rule("4 · preflight — the click is the last line of defence")
        shown = [i.job_key for i in gated.items]
        alive = await _a_clickable_listing(pool, shown)
        hosts.kill(alive[2])  # it dies between the sweep and the click
        preflight = PreflightService(
            store,
            writer,
            hosts,
            k_for=lambda _s: 50_000.0,
            policies=await _policy_lookup(store),
        )
        result = await preflight.check(alive[0], now=now + timedelta(minutes=30))
        after = await gate.filter_deck(deck)
        out += [
            "",
            f"    {alive[1][:8]} was OPEN when the sweep saw it, then closed.",
            f"    a user clicks it  ->  state={result.state.name}"
            f"  applyable={result.applyable}  probed={result.probed}",
            f"    reason={result.reason.value}   removed for everyone: {result.job_closed}",
            "",
            "      "
            + "  ".join((i.job_key[:8] + ("*" if i.promoted else "")) for i in after.items),
            f"      ({len(after.removed)} removed, "
            f"{sum(1 for i in after.items if i.promoted)} promoted from reserve — *)",
            "",
            "    Caught synchronously, before the application went in. The highest-value",
            "    probe in the system, paid for by the user who benefits (§5.6) — and the",
            "    same write took it off every other deck too.",
        ]

        # ---------------------------------------------------------- 5. report
        out += _rule("5 · user reports — the cheapest evidence, and the fastest")
        target = await _an_open_job(pool)
        before = len(hosts.requests)
        await writer.report_unapplyable(target, "user-a")
        count, applied = await writer.report_unapplyable(target, "user-b")
        out += [
            "",
            f"    two distinct users reported {target}",
            f"    reports={count}  closed={bool(applied and applied.changed)}"
            f"  HTTP requests used: {len(hosts.requests) - before}",
            "",
            "    No probe. The only signal that comes from somebody who actually",
            "    tried to apply, and it reaches the gate immediately (§4.3 rule 2).",
        ]

        # --------------------------------------------------------- 6. metrics
        out += _rule("6 · metrics (§10) — including the one that must be measured")
        metrics = await store.metrics()
        out += [
            "",
            f"    jobs {metrics.jobs_total}   listings {metrics.listings_total}"
            f"   verdict coverage {metrics.verdict_coverage:.0%}",
            f"    expected stale-impression rate: "
            f"{metrics.expected_stale_impression_rate:.6f}"
            f"  ({metrics.expected_stale_impression_rate * 1e6:,.0f} per million)",
            f"    probes in the last day: {dict(metrics.probes_24h_by_source)}",
            "    quota utilisation:      "
            + str({k: f"{v:.3%}" for k, v in metrics.quota_utilisation.items()}),
            f"    verdict provenance:     {dict(metrics.verdicts_by_rule)}",
            f"    sweeper lag p95:        {metrics.sweeper_lag_s_p95:,.0f}s"
            f"   overdue: {metrics.overdue_listings}",
            "",
            "    false_close_rate is absent on purpose. §10 calls it the guardrail",
            "    metric; measuring it needs ground truth about jobs we declared",
            "    closed, which nobody has. A zero there would be a dashboard saying",
            "    the dangerous error never happens, on no evidence at all.",
        ]
        out += await _hazard(store)

        # ---------------------------------------------------- 7. over HTTP
        out += await _try_it_yourself(pool)

    finally:
        await redis.aclose()
        await pool.close()

    return out


# --------------------------------------------------------------------------- #
#  the small queries the transcript needs
# --------------------------------------------------------------------------- #


async def _reset(pool: object, redis: object) -> None:
    """A demo must be rerunnable and say the same thing twice."""
    await pool.execute(  # type: ignore[attr-defined]
        "TRUNCATE job, listing_liveness, job_liveness, probe_log, "
        "deck_item, user_report, source_policy RESTART IDENTITY CASCADE"
    )
    await redis.flushdb()  # type: ignore[attr-defined]


async def _seed_impressions(pool: object) -> list[str]:
    """Give the listings a realistic popularity curve.

    Without this the primary metric reads 0.000000, which is not a result —
    it is the absence of a workload. `stale_impression_rate` is impression-
    weighted by construction (§7.1), so with every listing at zero
    impressions the number is vacuously perfect, and a demo that printed it
    would be lying by arithmetic.

    The curve is the same Zipf the cost model uses, so what the demo prints
    and what §7.2 argues are the same calculation on the same shape.
    """
    ids = [
        r["stable_job_id"]
        for r in await pool.fetch(  # type: ignore[attr-defined]
            "SELECT stable_job_id FROM listing_liveness ORDER BY stable_job_id"
        )
    ]
    impressions = zipf_impressions(len(ids), total_impressions=200_000.0)
    for stable_job_id, value in zip(ids, impressions, strict=True):
        await pool.execute(  # type: ignore[attr-defined]
            "UPDATE listing_liveness SET impressions = $2 WHERE stable_job_id = $1",
            stable_job_id,
            int(value),
        )
    cut = max(1, len(ids) // 5)
    share = sum(impressions[:cut]) / sum(impressions)
    return [
        "",
        f"    a day of traffic: {sum(impressions):,.0f} impressions over"
        f" {len(ids)} listings, Zipf-shaped —",
        f"    the top {cut} carry {share:.0%}. The stale-impression rate is impression-weighted",
        "    (§7.1), so with no workload it reads a vacuous zero.",
    ]


async def _classification_table(pool: object) -> list[str]:
    rows = await pool.fetch(  # type: ignore[attr-defined]
        "SELECT sp.source_class, count(*) AS n "
        "FROM listing_liveness l JOIN source_policy sp ON sp.source = l.source "
        "GROUP BY sp.source_class ORDER BY sp.source_class"
    )
    names = {0: "A authoritative", 1: "B scrapeable", 2: "C hard", 3: "D unknown"}
    lines = ["", "    verifiability, read off the apply URL rather than the source label:"]
    lines += [f"      {names[r['source_class']]:<18} {r['n']}" for r in rows]
    return lines


async def _feed_batching_note(pool: object, feed_reads: int) -> list[str]:
    board = await pool.fetchval(  # type: ignore[attr-defined]
        "SELECT count(*) FROM listing_liveness WHERE ats_board = 'northwind'"
    )
    tier_a = await pool.fetchval(  # type: ignore[attr-defined]
        "SELECT count(*) FROM listing_liveness WHERE ats_board IS NOT NULL"
    )
    return [
        f"    {tier_a} Tier-A listings cost {feed_reads} feed reads, because a feed is",
        f"    read per *board*: all {board} Northwind requisitions came from one call.",
        "    One of them was absent from that feed and is now CLOSED — absence is the",
        "    only evidence that proves closure rather than merely suggesting it (§6).",
    ]


DECK_ID = "demo-1"


async def _persist_deck(pool: object, deck: list[DeckItem]) -> None:
    """Write the deck so `GET /deck/demo-1` has something to serve.

    The demo used to build this in memory and hand it straight to the gate,
    which was enough to *print* the transcript and left the API's headline
    endpoint returning 404 against the demo's own data. §4.6 is explicit that
    deck tables belong to the platform rather than to this system — but the
    seam has to be populated for anyone to see the gate work over HTTP.
    """
    await pool.executemany(  # type: ignore[attr-defined]
        "INSERT INTO deck_item (deck_id, job_key, rank, is_reserve) "
        "VALUES ($1, $2, $3, $4) ON CONFLICT (deck_id, job_key) DO NOTHING",
        [(DECK_ID, i.job_key, i.rank, i.is_reserve) for i in deck],
    )


async def _deck(pool: object, scale: ScaleSettings) -> list[DeckItem]:
    """Ranked by impressions, which is how a deck is actually built: the most
    shown job first. The reserve is the tail, as §4.6 describes.

    Both numbers come from configuration. `deck_size` was declared in
    `config.py` — with a validator, a `reserve_per_deck` property and a §4.6
    reference — and nothing read it, which makes `liveness config` print a
    number that changes nothing. A knob no code consults is worse than no
    knob: it invites someone to turn it.
    """
    rows = await pool.fetch(  # type: ignore[attr-defined]
        "SELECT job_key, sum(impressions) AS imp FROM listing_liveness "
        "GROUP BY job_key ORDER BY imp DESC LIMIT $1",
        scale.deck_size,
    )
    return [
        DeckItem(job_key=r["job_key"], rank=i, is_reserve=i >= scale.jobs_shown)
        for i, r in enumerate(rows)
    ]


async def _a_clickable_listing(pool: object, shown: list[str]) -> tuple[str, str, str]:
    """A listing the sweep left OPEN that is *on the visible deck*.

    Choosing from what is shown is not stage-management — it is what a user
    does. A click lands on a job somebody was offered, so the demonstration is
    only honest if the clicked job is one of those.
    """
    row = await pool.fetchrow(  # type: ignore[attr-defined]
        "SELECT l.stable_job_id, l.job_key, l.apply_url "
        "FROM listing_liveness l JOIN source_policy sp ON sp.source = l.source "
        "WHERE l.state = 0 AND sp.source_class <> 0 AND l.job_key = ANY($1) "
        "ORDER BY l.impressions DESC LIMIT 1",
        shown,
    )
    return row["stable_job_id"], row["job_key"], row["apply_url"]


async def _an_open_job(pool: object) -> str:
    return await pool.fetchval(  # type: ignore[attr-defined]
        "SELECT job_key FROM job_liveness WHERE state <> 1 ORDER BY job_key LIMIT 1"
    )


async def _policy_lookup(store: PostgresLivenessStore):
    policies = {p.source: p for p in await store.source_policies()}
    return lambda source: policies[source]


async def _try_it_yourself(pool: object) -> list[str]:
    """Everything above just ran against a database that is still there.

    The demo deliberately does not tear down: `make serve` picks up exactly
    this state, so the same system can be poked over HTTP with real ids
    instead of described. The ids below are read back out of the database, so
    they are correct for *this* run rather than copied from an older one.
    """
    listing = await pool.fetchrow(  # type: ignore[attr-defined]
        "SELECT l.stable_job_id FROM listing_liveness l "
        "JOIN source_policy sp ON sp.source = l.source "
        "WHERE l.state = 0 AND sp.source_class <> 0 "
        "ORDER BY l.impressions DESC LIMIT 1"
    )
    job = await pool.fetchval(  # type: ignore[attr-defined]
        "SELECT job_key FROM job_liveness WHERE state <> 1 ORDER BY job_key LIMIT 1"
    )
    lines = _rule("7 · the same state, over HTTP")
    lines += [
        "",
        "    Nothing was torn down. `make serve` serves exactly what you just read:",
        "",
        f"      curl localhost:8000/deck/{DECK_ID}",
        "          the gated deck — closed jobs already removed, reserves promoted",
        "",
        "      curl -X POST localhost:8000/preflight \\",
        '           -H "content-type: application/json" \\',
        f'           -d \'{{"stable_job_id": "{listing["stable_job_id"]}"}}\'',
        "          a click: verified synchronously, and the verdict is written back",
        "",
        "      curl -X POST localhost:8000/report \\",
        '           -H "content-type: application/json" \\',
        f'           -d \'{{"job_key": "{job}", "user_id": "you"}}\'',
        "          report it twice with different user_ids and it closes, no probe",
        "",
        "      curl localhost:8000/metrics        §10, live",
        "      open http://localhost:8000/docs    every endpoint, with schemas",
        "",
        "    Run `make demo` again to reset to this exact state.",
    ]
    return lines


async def _hazard(store: PostgresLivenessStore) -> list[str]:
    exposure = await store.hazard_exposure()
    seeds = {p.source: p.lambda_per_day for p in await store.source_policies()}
    fits = [
        fit(source, closures=c, exposure_days=d, seed=seeds.get(source, 0.02))
        for source, (c, d) in exposure.items()
    ]
    lines = [
        "",
        "    λ, the per-day close hazard, fitted from probe_log (§4.5, §10):",
    ]
    lines += render(fits)
    lines += [
        "    One demo cycle cannot produce ten closures per source, so every row",
        "    keeps its seed — which is the correct outcome and the point of the",
        "    guard. The arithmetic is exercised; the verdict is honest.",
    ]
    return lines
