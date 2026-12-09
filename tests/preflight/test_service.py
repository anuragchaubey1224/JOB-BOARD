"""Preflight end to end against doubles: what it spends, and what it writes back."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from tests.doubles import NOW, RecordingStore, ScriptedFetcher, claim, ok, policy

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.preflight.freshness import Reason
from liveness.preflight.service import PreflightService, UnknownListing
from liveness.preflight.singleflight import SingleFlight
from liveness.probes.http import FetchFailed, Response
from liveness.scheduler.policy import ttl_seconds

K = 500_000.0
LINKEDIN = policy("linkedin")


def service(store, writer_for, fetcher, **kwargs) -> PreflightService:
    kwargs.setdefault("jitter", lambda: 0.0)
    return PreflightService(
        store,
        writer_for(store),
        fetcher,
        k_for=lambda _source: K,
        policies=lambda _source: LINKEDIN,
        **kwargs,
    )


def stored(state: Liveness, *, n: int = 1, age_s: float | None = 60, **kw):
    """A `Claim` as the store would hand it back, with a liveness and an age."""
    checked = None if age_s is None else NOW - timedelta(seconds=age_s)
    base = claim(n, **kw)
    return type(base)(
        listing=base.listing,
        impressions=base.impressions,
        consecutive_fail=base.consecutive_fail,
        state=state,
        last_checked_at=checked,
    )


# =========================================================================== #
#  trusting
# =========================================================================== #


async def test_a_fresh_open_listing_costs_no_request(writer_for) -> None:
    """The common case, and the one §5.6 is about: the Apply link opens
    immediately instead of waiting half a second for a probe."""
    store = RecordingStore([stored(Liveness.OPEN, age_s=60)])
    fetcher = ScriptedFetcher()

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.probed is False
    assert result.reason is Reason.FRESH
    assert result.state is Liveness.OPEN
    assert result.applyable is True
    assert fetcher.urls == []
    assert store.applied == []


async def test_trusting_writes_nothing_at_all(writer_for) -> None:
    """Worth its own assertion: a "cheap" path that still writes a row is not
    a cheap path. 27,446 of these a day."""
    store = RecordingStore([stored(Liveness.OPEN, age_s=10)])
    await service(store, writer_for, ScriptedFetcher()).check("linkedin:1", now=NOW)
    assert store.applied == []


async def test_a_closed_listing_is_reported_without_a_probe(writer_for) -> None:
    store = RecordingStore([stored(Liveness.CLOSED, age_s=10_000_000)])
    fetcher = ScriptedFetcher()

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.probed is False
    assert result.applyable is False
    assert fetcher.urls == []


# =========================================================================== #
#  probing
# =========================================================================== #


async def test_a_stale_listing_is_probed_and_the_result_written_back(writer_for) -> None:
    c = stored(Liveness.OPEN, age_s=5_000)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url)})

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.probed is True
    assert result.reason is Reason.STALE
    assert len(store.applied) == 1
    assert store.verdicts["linkedin:1"].kind is ProbeKind.HTTP_OK


async def test_an_uncertain_listing_is_probed_however_fresh(writer_for) -> None:
    """The highest-value probe the system ever gets to make: the one case
    where it genuinely does not know, at the moment someone is about to spend
    a tailoring session on the answer."""
    c = stored(Liveness.UNCERTAIN, age_s=1)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url)})

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.probed is True
    assert result.reason is Reason.UNCERTAIN


async def test_a_closure_found_at_preflight_removes_the_job_for_everyone(writer_for, cache) -> None:
    """§5.2 through the click path. The user who pressed Apply is told now,
    and the same single write takes it off every other deck — because there is
    no per-user state to fan out to."""
    c = stored(Liveness.OPEN, age_s=5_000)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: Response(status=404, final_url="x", text="")})

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.state is Liveness.CLOSED
    assert result.applyable is False
    assert result.job_closed is True
    assert await cache.closed_among([c.listing.job_key]) == {c.listing.job_key}


# =========================================================================== #
#  clicks subsidise the sweep
# =========================================================================== #


async def test_a_preflight_probe_pushes_next_check_at_forward(writer_for) -> None:
    """§5.6's last paragraph, and the reason preflight is a producer rather
    than only a consumer: a clicked job does not need sweeping, so the
    sweeper's budget is freed for the cold tail where the sqrt-rule spends
    least and staleness accumulates most."""
    c = stored(Liveness.OPEN, age_s=5_000, impressions=10_000)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url)})

    await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    expected = ttl_seconds(10_000, k=K, min_ttl_s=LINKEDIN.min_ttl_s, max_ttl_s=LINKEDIN.max_ttl_s)
    assert store.ttl_for("linkedin:1") == pytest.approx(expected)


async def test_a_clicked_probe_counts_as_the_same_probe_the_sweeper_would_run(
    writer_for,
) -> None:
    """Both callers go through `interval_after_probe`. If preflight used a
    different rule, a click would quietly move a job onto a schedule the
    budget was never solved for — and "clicks subsidise the sweep" would stop
    being true in the only sense that matters."""
    import inspect

    from liveness.preflight import service as preflight_module
    from liveness.sweeper import sweeper as sweeper_module

    for module in (preflight_module, sweeper_module):
        assert "interval_after_probe" in inspect.getsource(module)
        assert "backoff_ttl_s(" not in inspect.getsource(module)


async def test_a_failed_preflight_probe_backs_the_listing_off(writer_for) -> None:
    c = stored(Liveness.OPEN, age_s=5_000, consecutive_fail=2)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: FetchFailed("timeout")})

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.state is Liveness.UNCERTAIN
    assert store.ttl_for("linkedin:1") == pytest.approx(3_600.0)  # 900 * 2**2


async def test_a_failed_probe_never_blocks_the_application(writer_for) -> None:
    """P3, pointed at the user. Refusing an application because the system
    could not reach a page would be the system's failure charged to the
    person — so UNCERTAIN stays applyable, and the caller warns instead."""
    c = stored(Liveness.OPEN, age_s=5_000)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: FetchFailed("dns")})

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.state is Liveness.UNCERTAIN
    assert result.applyable is True


async def test_a_timeout_is_never_laundered_into_an_open(writer_for) -> None:
    """There is deliberately no try/except around the probe that falls back to
    the stored state. `HttpProbe` already turns a failure into UNCERTAIN, and
    catching it here would hand the user a confident OPEN built out of a
    timeout."""
    c = stored(Liveness.OPEN, age_s=5_000)
    store = RecordingStore([c])
    fetcher = ScriptedFetcher({c.listing.apply_url: FetchFailed("timeout")})

    result = await service(store, writer_for, fetcher).check("linkedin:1", now=NOW)

    assert result.state is not Liveness.OPEN
    assert store.verdicts["linkedin:1"].state is Liveness.UNCERTAIN


# =========================================================================== #
#  coalescing and counters
# =========================================================================== #


async def test_simultaneous_clicks_on_one_listing_make_one_request(writer_for) -> None:
    """Insurance, not a saving: measured collision probability on the hottest
    job is ~0.1%. What this bounds is the tail — a job going viral, a retry
    storm, or a source that has slowed to seconds a request."""
    c = stored(Liveness.OPEN, age_s=5_000)
    store = RecordingStore([c])

    release = asyncio.Event()

    class SlowFetcher(ScriptedFetcher):
        async def get(self, url, *, etag=None, last_modified=None):
            await release.wait()
            return await super().get(url, etag=etag, last_modified=last_modified)

    fetcher = SlowFetcher({c.listing.apply_url: ok(c.listing.apply_url)})
    svc = service(store, writer_for, fetcher, singleflight=SingleFlight())

    waiters = [asyncio.create_task(svc.check("linkedin:1", now=NOW)) for _ in range(10)]
    await asyncio.sleep(0)
    release.set()
    results = await asyncio.gather(*waiters)

    assert len(fetcher.urls) == 1
    assert len(store.applied) == 1
    assert sum(1 for r in results if r.joined) == 9
    assert {r.state for r in results} == {Liveness.OPEN}


async def test_the_counters_say_whether_the_budget_is_earning_its_keep(
    writer_for,
) -> None:
    """`probe_rate` is the number §5.6 is about. 1.0 means `F` is buying
    nothing and should be raised; a collapse towards 0 means jobs are being
    trusted that nobody is checking."""
    claims = [
        stored(Liveness.OPEN, n=1, age_s=10),  # fresh  -> trusted
        stored(Liveness.CLOSED, n=2, age_s=10),  # closed -> trusted
        stored(Liveness.OPEN, n=3, age_s=9_000),  # stale  -> probed
    ]
    store = RecordingStore(claims)
    fetcher = ScriptedFetcher({c.listing.apply_url: ok(c.listing.apply_url) for c in claims})
    svc = service(store, writer_for, fetcher)

    for i in (1, 2, 3):
        await svc.check(f"linkedin:{i}", now=NOW)

    assert svc.counters.requests == 3
    assert svc.counters.probed == 1
    assert svc.counters.probe_rate == pytest.approx(1 / 3)
    assert svc.counters.by_reason == {Reason.FRESH: 1, Reason.CLOSED: 1, Reason.STALE: 1}


# =========================================================================== #
#  edges
# =========================================================================== #


async def test_an_unknown_listing_is_an_error_not_an_open(writer_for) -> None:
    """Silence here would mean a typo'd id reading as "fine, apply away"."""
    store = RecordingStore([])
    with pytest.raises(UnknownListing):
        await service(store, writer_for, ScriptedFetcher()).check("linkedin:99", now=NOW)


async def test_a_feed_backed_listing_is_answered_from_the_mirror(writer_for) -> None:
    c = stored(
        Liveness.OPEN,
        age_s=10_000_000,
        source="greenhouse",
        board="acme",
        source_class=SourceClass.AUTHORITATIVE,
    )
    store = RecordingStore([c])
    fetcher = ScriptedFetcher()

    result = await service(store, writer_for, fetcher).check("greenhouse:1", now=NOW)

    assert result.reason is Reason.FEED_MIRROR
    assert fetcher.urls == []
