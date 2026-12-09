"""The loop: what it claims, what it spends, and what it refuses to conclude."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from tests.sweeper.conftest import (
    GREENHOUSE,
    NOW,
    Frozen,
    RecordingStore,
    ScriptedFetcher,
    Ticking,
    claim,
    ok,
    policy,
)

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.probes.http import FetchFailed, Response
from liveness.scheduler.policy import ttl_seconds
from liveness.scheduler.quota import TokenBucket
from liveness.sweeper.plan import SourcePlan
from liveness.sweeper.sweeper import Sweeper

K = 50_000.0


def plan_for(pol=None, *, rps: float | None = None, k: float = K) -> SourcePlan:
    pol = pol or policy()
    bucket = TokenBucket(rps if rps is not None else pol.rps_limit, burst=1_000)
    return SourcePlan(policy=pol, bucket=bucket, k=k, population=1_000)


def build(store, writer_for, fetcher, *, clock=None, jitter=lambda: 0.0) -> Sweeper:
    return Sweeper(store, writer_for(store), fetcher, clock=clock or Ticking(), jitter=jitter)


# =========================================================================== #
#  the invariant with teeth
# =========================================================================== #


@pytest.mark.parametrize(
    ("answer", "label"),
    [
        (FetchFailed("connection reset"), "network error"),
        (Response(status=500, final_url="x", text=""), "server error"),
        (Response(status=503, final_url="x", text=""), "service unavailable"),
        (Response(status=429, final_url="x", text=""), "rate limited"),
        (Response(status=403, final_url="x", text=""), "blocked"),
        (Response(status=401, final_url="x", text=""), "unauthorised"),
    ],
)
async def test_no_failure_can_close_a_job(writer_for, answer, label) -> None:
    """**The invariant Part 6 exists to protect.**

    Every one of these is a plausible thing for a job page to do on a bad day,
    and every one of them is *more* likely to happen to many listings at once
    than to one. A sweeper that read any of them as "closed" would remove a
    large slice of a source's jobs from every user's deck simultaneously, for
    a reason that traces to no evidence about any job.

    Checked by reading what was written, not by inspecting the code path, so
    it holds however the code is rearranged.
    """
    claims = [claim(n) for n in range(1, 4)]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher({c.listing.apply_url: answer for c in claims})

    await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    # How many get written varies — a 429 stands the batch down after the
    # first one, which is itself the right behaviour. What must not vary is
    # the state of every verdict that *is* written.
    assert store.applied, label
    for verdict in store.verdicts.values():
        assert verdict.state is Liveness.UNCERTAIN, label
        assert verdict.is_failure, label


async def test_an_unreadable_board_closes_nothing(writer_for) -> None:
    """The same invariant on the Tier-A path, where it is worth more: one feed
    read settles every listing on a board, so one misread closes a whole
    company's pipeline at once."""
    claims = [
        claim(n, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE)
        for n in range(1, 21)
    ]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher(
        {"https://boards-api.greenhouse.io/v1/boards/acme/jobs": FetchFailed("timeout")}
    )

    result = await build(store, writer_for, fetcher).sweep(plan_for(GREENHOUSE), now=NOW)

    assert result.failures == 20
    assert {v.state for v in store.verdicts.values()} == {Liveness.UNCERTAIN}


async def test_a_board_that_answers_with_garbage_is_not_an_empty_board(writer_for) -> None:
    """200 OK with a body that is not the JSON we expect — an error page, a
    login wall, a CDN notice. `json.loads` raises, and the batch becomes
    uncertain rather than becoming twenty closures."""
    claims = [
        claim(n, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE)
        for n in (1, 2)
    ]
    store = RecordingStore(claims)
    url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    fetcher = ScriptedFetcher({url: ok(url, "<html>Access denied</html>")})

    await build(store, writer_for, fetcher).sweep(plan_for(GREENHOUSE), now=NOW)

    assert {v.state for v in store.verdicts.values()} == {Liveness.UNCERTAIN}


async def test_a_board_that_is_genuinely_empty_does_close_its_listings(writer_for) -> None:
    """The other side of the same line, and the reason the distinction has to
    be made in code rather than by hoping: an empty feed is real evidence, and
    in Tier A it is authoritative."""
    claims = [
        claim(n, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE)
        for n in (1, 2)
    ]
    store = RecordingStore(claims)
    url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    fetcher = ScriptedFetcher({url: ok(url, json.dumps({"jobs": []}))})

    await build(store, writer_for, fetcher).sweep(plan_for(GREENHOUSE), now=NOW)

    assert {v.state for v in store.verdicts.values()} == {Liveness.CLOSED}
    assert {v.confidence for v in store.verdicts.values()} == {1.0}


# =========================================================================== #
#  cost
# =========================================================================== #


async def test_a_board_read_settles_every_listing_on_it(writer_for) -> None:
    """Why Tier A is nearly free. Fifty listings, one request — and `requests`
    counts what the quota is actually denominated in, which is not `probed`."""
    claims = [
        claim(n, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE)
        for n in range(1, 51)
    ]
    store = RecordingStore(claims)
    url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    payload = {"jobs": [{"id": n} for n in range(1, 26)]}
    fetcher = ScriptedFetcher({url: ok(url, json.dumps(payload))})

    result = await build(store, writer_for, fetcher).sweep(plan_for(GREENHOUSE), now=NOW)

    assert len(fetcher.urls) == 1
    assert result.feed_reads == 1
    assert result.probed == 0
    assert result.requests == 1
    assert result.verdicts == 50
    assert sum(1 for v in store.verdicts.values() if v.state is Liveness.CLOSED) == 25


async def test_listings_on_different_boards_cost_one_request_each(writer_for) -> None:
    claims = [
        claim(1, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE),
        claim(2, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE),
        claim(3, source="greenhouse", board="globex", source_class=SourceClass.AUTHORITATIVE),
    ]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher()
    for board in ("acme", "globex"):
        url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
        fetcher.script(url, ok(url, json.dumps({"jobs": [{"id": 1}, {"id": 2}, {"id": 3}]})))

    result = await build(store, writer_for, fetcher).sweep(plan_for(GREENHOUSE), now=NOW)

    assert result.feed_reads == 2
    assert result.verdicts == 3


async def test_a_mixed_batch_splits_by_what_the_listing_supports(writer_for) -> None:
    """The split is driven by `source_class` and a board token, not by the
    source's name — so a source gaining an ATS board becomes batchable by an
    UPDATE, with no deploy."""
    batchable = claim(1, source="greenhouse", board="acme", source_class=SourceClass.AUTHORITATIVE)
    # Authoritative class, but nobody has backfilled a board token for it yet.
    unbatchable = claim(2, source="greenhouse")
    store = RecordingStore([batchable, unbatchable])
    fetcher = ScriptedFetcher()
    url = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
    fetcher.script(url, ok(url, json.dumps({"jobs": [{"id": 1}]})))
    fetcher.script(unbatchable.listing.apply_url, ok(unbatchable.listing.apply_url))

    result = await build(store, writer_for, fetcher).sweep(plan_for(GREENHOUSE), now=NOW)

    assert result.feed_reads == 1
    assert result.probed == 1


# =========================================================================== #
#  restraint
# =========================================================================== #


async def test_work_beyond_the_quota_is_deferred_not_dropped(writer_for) -> None:
    """The lease is what makes deferring safe: `claim_due` already pushed
    `next_check_at` out, so unspent claims come back on their own. Nothing is
    held in memory and nothing is lost if the worker dies."""
    claims = [claim(n) for n in range(1, 11)]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url) for c in claims})
    sweeper = Sweeper(store, writer_for(store), fetcher, clock=Frozen())
    # Frozen clock, burst of 3: three requests exist and no more accrue.
    plan = SourcePlan(policy=policy(), bucket=TokenBucket(2.0, burst=3), k=K, population=10)

    result = await sweeper.sweep(plan, now=NOW)

    assert result.probed == 3
    assert result.deferred == 7
    assert len(store.applied) == 3


async def test_being_rate_limited_stops_the_batch(writer_for) -> None:
    """§8: a blocked source is never evidence about a job, so continuing would
    spend quota to collect more 429s and learn nothing. The listing stays
    UNCERTAIN and the rest of the batch is left for the lease to return."""
    claims = [claim(n) for n in range(1, 9)]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url) for c in claims})
    fetcher.script(claims[1].listing.apply_url, Response(status=429, final_url="x", text=""))

    result = await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    assert result.rate_limited is True
    assert result.probed == 2
    assert result.deferred == 6
    assert store.verdicts["linkedin:2"].kind is ProbeKind.RATE_LIMITED
    assert store.verdicts["linkedin:2"].state is Liveness.UNCERTAIN


async def test_a_disabled_source_is_not_even_claimed(writer_for) -> None:
    """Returning before the claim matters: claiming would push `next_check_at`
    out by a lease for work that is not going to happen, so disabling a source
    for an hour would silently delay its listings by an hour afterwards."""
    store = RecordingStore([claim(1)])
    sweeper = build(store, writer_for, ScriptedFetcher())

    result = await sweeper.sweep(plan_for(policy(enabled=False)), now=NOW)

    assert store.claim_calls == []
    assert result.claimed == 0


# =========================================================================== #
#  rescheduling
# =========================================================================== #


async def test_a_successful_probe_goes_back_on_the_sqrt_rule(writer_for) -> None:
    hot = claim(1, impressions=10_000)
    cold = claim(2, impressions=4)
    store = RecordingStore([hot, cold])
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url) for c in (hot, cold)})

    await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    pol = policy()
    for c in (hot, cold):
        expected = ttl_seconds(c.impressions, k=K, min_ttl_s=pol.min_ttl_s, max_ttl_s=pol.max_ttl_s)
        assert store.ttl_for(c.listing.stable_job_id) == pytest.approx(expected)
    assert store.ttl_for("linkedin:1") < store.ttl_for("linkedin:2")


async def test_a_failed_probe_leaves_the_popularity_rule_entirely(writer_for) -> None:
    """A timing-out host is one whose most popular jobs are exactly the ones
    worth not hammering, so after a failure the interval comes from the
    failure count and popularity stops mattering at all.

    Checked by giving two listings a 500x difference in impressions: on a
    successful probe their intervals differ by more than an hour, and on a
    failed one they are identical.
    """
    hot = claim(1, impressions=50_000, consecutive_fail=3)
    cold = claim(2, impressions=100, consecutive_fail=3)
    store = RecordingStore([hot, cold])
    fetcher = ScriptedFetcher({c.listing.apply_url: FetchFailed("timeout") for c in (hot, cold)})

    await build(store, writer_for, fetcher).sweep(plan_for(k=5_000_000.0), now=NOW)

    assert store.ttl_for("linkedin:1") == store.ttl_for("linkedin:2") == pytest.approx(7_200.0)
    # ... whereas the sqrt-rule would have put an hour and a half between them
    sqrt_gap = abs(
        ttl_seconds(100, k=5_000_000.0, min_ttl_s=900, max_ttl_s=1_209_600)
        - ttl_seconds(50_000, k=5_000_000.0, min_ttl_s=900, max_ttl_s=1_209_600)
    )
    assert sqrt_gap > 3_600


@pytest.mark.parametrize(("fails", "expected"), [(0, 900), (1, 1_800), (3, 7_200), (20, 1_209_600)])
async def test_backoff_doubles_and_then_stops_at_the_ceiling(
    writer_for, fails: int, expected: float
) -> None:
    c = claim(1, consecutive_fail=fails)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: FetchFailed("nope")})

    await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    assert store.ttl_for("linkedin:1") == pytest.approx(expected)


async def test_retries_are_jittered_so_a_failed_batch_does_not_return_in_lockstep(
    writer_for,
) -> None:
    """Without this, a source that fails a whole batch retries that whole batch
    at the same instant, forever — which from the source's side is
    indistinguishable from an attack by the system it just stopped answering."""
    claims = [claim(n) for n in range(1, 9)]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher({c.listing.apply_url: FetchFailed("down") for c in claims})
    spread = iter([0.0, 0.2, 0.4, 0.6, 0.8, 0.9, 0.1, 0.3])
    sweeper = Sweeper(
        store, writer_for(store), fetcher, clock=Ticking(), jitter=lambda: next(spread)
    )

    await sweeper.sweep(plan_for(), now=NOW)

    ttls = {store.ttl_for(c.listing.stable_job_id) for c in claims}
    assert len(ttls) == 8
    assert min(ttls) >= 450.0  # never less than half the interval
    assert max(ttls) <= 900.0


# =========================================================================== #
#  shape
# =========================================================================== #


async def test_the_sweeper_holds_no_state_between_batches(writer_for) -> None:
    """One instance serves every source. What differs per source is a plan,
    and a plan is an argument."""
    store = RecordingStore([claim(n) for n in range(1, 4)])
    fetcher = ScriptedFetcher(
        {
            f"https://linkedin.example/jobs/{n}": ok(f"https://linkedin.example/jobs/{n}")
            for n in range(1, 4)
        }
    )
    sweeper = build(store, writer_for, fetcher)
    before = {k: getattr(sweeper, k) for k in sweeper.__dict__ if k != "_probe"}

    await sweeper.sweep(plan_for(), now=NOW)
    await sweeper.sweep(plan_for(), now=NOW)

    assert {k: getattr(sweeper, k) for k in before} == before


async def test_a_cycle_plans_each_enabled_source_and_skips_the_rest(writer_for) -> None:
    """Planning lives inside the cycle because that is its cadence: a policy
    edited between cycles takes effect at the next one, which is what makes
    `source_policy` an operational control rather than a config file."""
    store = RecordingStore(
        [claim(1, source="linkedin"), claim(2, source="unstop")],
        policies=[policy("linkedin"), policy("unstop", enabled=False), GREENHOUSE],
        impressions={"linkedin": [100.0, 10.0], "greenhouse": []},
    )
    fetcher = ScriptedFetcher(
        {"https://linkedin.example/jobs/1": ok("https://linkedin.example/jobs/1")}
    )

    results = await build(store, writer_for, fetcher).run_cycle(now=NOW)

    assert [r.source for r in results] == ["greenhouse", "linkedin"]
    assert store.impressions_calls == ["greenhouse", "linkedin"]
    assert [c["source"] for c in store.claim_calls] == ["greenhouse", "linkedin"]


async def test_the_claim_is_leased_so_a_dead_worker_strands_nothing(writer_for) -> None:
    store = RecordingStore([claim(1)])
    fetcher = ScriptedFetcher(
        {"https://linkedin.example/jobs/1": ok("https://linkedin.example/jobs/1")}
    )

    await build(store, writer_for, fetcher).sweep(plan_for(), limit=50, lease_s=120, now=NOW)

    assert store.claim_calls == [{"source": "linkedin", "limit": 50, "lease_s": 120}]


async def test_a_closure_is_reported_so_the_caller_can_act_on_it(writer_for, cache) -> None:
    """`changed` is the whole of R2: one write, and the job is gone from every
    deck because no per-user state exists to fan out to."""
    c = claim(1)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: Response(status=404, final_url="x", text="")})

    result = await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    assert result.changed == 1
    assert result.closed == ["jobkey0000000001"]
    assert await cache.closed_among(["jobkey0000000001"]) == {"jobkey0000000001"}


async def test_conditional_validators_are_carried_into_the_request(writer_for) -> None:
    """Part 4 reads them off the listing; Part 2 stores them back. The sweeper
    is the loop that closes the circle, and a 304 is a fraction of a fetch on
    a system whose binding constraint is per-source quota."""
    c = claim(1)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher(
        {
            c.listing.apply_url: Response(
                status=200,
                final_url=c.listing.apply_url,
                text="ok",
                headers={"ETag": 'W/"abc"'},
            )
        }
    )

    await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    assert store.verdicts["linkedin:1"].detail["etag"] == 'W/"abc"'


async def test_nothing_due_costs_nothing(writer_for) -> None:
    store = RecordingStore([])
    fetcher = ScriptedFetcher()

    result = await build(store, writer_for, fetcher).sweep(plan_for(), now=NOW)

    assert result == type(result)(source="linkedin")
    assert fetcher.urls == []


async def test_every_verdict_is_stamped_with_the_caller_s_clock(writer_for) -> None:
    """So a replay harness can sweep history without the verdicts drifting to
    today, and so `next_check_at` is relative to the same instant."""
    c = claim(1)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url)})
    moment = NOW - timedelta(days=30)

    await build(store, writer_for, fetcher).sweep(plan_for(), now=moment)

    assert store.verdicts["linkedin:1"].observed_at == moment
    assert store.next_check_for("linkedin:1") > moment


async def test_running_out_of_quota_stops_the_board_tier_too(writer_for) -> None:
    """Out of quota is a fact about the source, not about one board, so the
    tier stops rather than walking the rest of the dict failing to spend.

    Deferral is safe for the same reason as in Tier B: `claim_due` already
    pushed every one of these out by a lease, so they come back without
    anything being held in memory.
    """
    claims = [
        claim(n, source="greenhouse", board=f"board{n}", source_class=SourceClass.AUTHORITATIVE)
        for n in range(1, 6)
    ]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher()
    for n in range(1, 6):
        url = f"https://boards-api.greenhouse.io/v1/boards/board{n}/jobs"
        fetcher.script(url, ok(url, json.dumps({"jobs": [{"id": n}]})))
    sweeper = Sweeper(store, writer_for(store), fetcher, clock=Frozen())
    plan = SourcePlan(policy=GREENHOUSE, bucket=TokenBucket(2.0, burst=2), k=K, population=5)

    result = await sweeper.sweep(plan, now=NOW)

    assert result.feed_reads == 2
    assert result.deferred == 3
    assert len(fetcher.urls) == 2
    assert result.verdicts == 2
