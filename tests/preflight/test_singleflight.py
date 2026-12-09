"""Coalescing. Insurance against a tail, not a saving — and tested as such."""

from __future__ import annotations

import asyncio

import pytest

from liveness.preflight.singleflight import SingleFlight


class Counter:
    """Work that takes a controllable amount of time and counts its runs."""

    def __init__(self) -> None:
        self.runs = 0
        self.gate = asyncio.Event()

    async def __call__(self) -> int:
        self.runs += 1
        await self.gate.wait()
        return self.runs


async def test_concurrent_callers_share_one_run() -> None:
    flight = SingleFlight()
    work = Counter()

    waiters = [asyncio.create_task(flight.do("job1", work)) for _ in range(20)]
    await asyncio.sleep(0)  # let them all reach the dedup check
    work.gate.set()
    results = await asyncio.gather(*waiters)

    assert work.runs == 1
    assert [value for value, _joined in results] == [1] * 20
    assert sum(1 for _v, joined in results if joined) == 19


async def test_the_leader_is_told_it_led() -> None:
    """So the caller can count collisions rather than assume them — the
    measured rate is ~0.1% and a metric that says otherwise means something
    changed."""
    flight = SingleFlight()
    work = Counter()
    work.gate.set()

    _value, joined = await flight.do("job1", work)
    assert joined is False


async def test_different_listings_do_not_share() -> None:
    flight = SingleFlight()
    work = Counter()
    work.gate.set()

    await asyncio.gather(flight.do("job1", work), flight.do("job2", work))
    assert work.runs == 2


async def test_nothing_is_retained_after_the_call() -> None:
    """Not a cache. The entry exists only while the work is in flight, which
    is what makes this safe on a result that must never be served stale: a
    second click a moment later gets a fresh probe, not a remembered one."""
    flight = SingleFlight()
    work = Counter()
    work.gate.set()

    await flight.do("job1", work)
    assert flight.inflight() == 0
    await flight.do("job1", work)
    assert work.runs == 2


async def test_a_failure_reaches_every_waiter() -> None:
    """Deliberate. The alternative is for followers to retry silently, which
    turns one failed probe on a struggling source into N at the moment it can
    least afford it."""
    flight = SingleFlight()
    started = asyncio.Event()

    async def boom() -> int:
        started.set()
        await asyncio.sleep(0)
        raise RuntimeError("source is down")

    waiters = [asyncio.create_task(flight.do("job1", boom)) for _ in range(5)]
    results = await asyncio.gather(*waiters, return_exceptions=True)

    assert all(isinstance(r, RuntimeError) for r in results)
    assert flight.inflight() == 0


async def test_a_failure_does_not_poison_the_next_caller() -> None:
    flight = SingleFlight()

    async def boom() -> int:
        raise RuntimeError("down")

    with pytest.raises(RuntimeError):
        await flight.do("job1", boom)

    work = Counter()
    work.gate.set()
    value, joined = await flight.do("job1", work)
    assert (value, joined) == (1, False)


async def test_a_cancelled_leader_does_not_start_a_second_probe() -> None:
    """The bug the done-callback cleanup exists to prevent.

    If the key were cleared in the leader's own `finally`, cancelling that
    caller — a user closing the tab — would release the key while the probe
    is still in flight under the shield, and the next click would start a
    second request to the same URL. On the hot path, on a rate-limited host.
    """
    flight = SingleFlight()
    work = Counter()

    leader = asyncio.create_task(flight.do("job1", work))
    await asyncio.sleep(0)
    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    assert flight.inflight() == 1  # still held: the work is still running
    follower = asyncio.create_task(flight.do("job1", work))
    await asyncio.sleep(0)
    work.gate.set()
    value, joined = await follower

    assert work.runs == 1
    assert (value, joined) == (1, True)


async def test_a_cancelled_follower_does_not_cancel_the_work() -> None:
    """`shield` both ways: one user giving up must not take the answer away
    from the others waiting on it."""
    flight = SingleFlight()
    work = Counter()

    leader = asyncio.create_task(flight.do("job1", work))
    follower = asyncio.create_task(flight.do("job1", work))
    await asyncio.sleep(0)
    follower.cancel()
    work.gate.set()

    value, joined = await leader
    assert (value, joined) == (1, False)
    assert work.runs == 1
