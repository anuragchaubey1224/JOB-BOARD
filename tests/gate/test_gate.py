"""The degradation ladder, which is the part that needs a failing dependency.

Principle P6 says the system degrades rather than blocks. That is a claim about
behaviour under failure, so it is tested by failing things: a cache that is
down, a cache that hangs, and both stores unreachable at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime

from liveness.domain.enums import Liveness, RollupRule
from liveness.domain.models import JobVerdict
from liveness.gate.gate import LivenessGate
from liveness.gate.models import DeckItem, GateSource
from liveness.store.memory import InMemoryLivenessCache, ReadOnlyStore, UnavailableCache

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def closed_verdict() -> JobVerdict:
    return JobVerdict(
        state=Liveness.CLOSED, rule=RollupRule.ATS_AUTHORITY, decided_by="gh:1", closed_at=NOW
    )


def deck(size: int = 14, *, shown: int = 10) -> list[DeckItem]:
    return [DeckItem(f"job{i:02d}", rank=i, is_reserve=i > shown) for i in range(1, size + 1)]


class SlowCache(InMemoryLivenessCache):
    """A cache that is up but not answering. The common failure, and the one a
    plain exception handler does not catch."""

    def __init__(self, delay_s: float) -> None:
        super().__init__()
        self._delay_s = delay_s

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        await asyncio.sleep(self._delay_s)
        return await super().closed_among(job_keys)


class UnavailableStore(ReadOnlyStore):
    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        raise ConnectionError("postgres unreachable")


# --------------------------------------------------------------- the normal rung


async def test_the_cache_answers_and_says_so() -> None:
    cache = InMemoryLivenessCache()
    await cache.publish("job03", closed_verdict())

    result = await LivenessGate(cache, ReadOnlyStore()).filter_deck(deck())

    assert result.source is GateSource.CACHE
    assert result.verified
    assert "job03" not in [item.job_key for item in result.items]
    assert result.removed == ("job03",)


async def test_an_empty_deck_asks_nothing() -> None:
    gate = LivenessGate(UnavailableCache(), UnavailableStore())
    result = await gate.filter_deck([])
    assert result.items == ()


# --------------------------------------------------------------- falling through


async def test_a_dead_cache_falls_through_to_the_store() -> None:
    """Slower, same answer. The rungs are ordered by latency, not authority:
    Postgres *is* the authority and is second precisely because the cache is a
    faithful copy of it."""
    store = ReadOnlyStore({"job03": closed_verdict()})

    result = await LivenessGate(UnavailableCache(), store).filter_deck(deck())

    assert result.source is GateSource.STORE
    assert result.verified
    assert result.removed == ("job03",)


async def test_a_hanging_cache_falls_through_rather_than_blocking_the_render() -> None:
    """The failure a try/except does not catch. A render is on a 300-800 ms
    budget; a cache that answers in five seconds has already lost, whether or
    not it eventually succeeds."""
    slow = SlowCache(delay_s=0.5)
    await slow.publish("job03", closed_verdict())
    store = ReadOnlyStore({"job03": closed_verdict()})

    gate = LivenessGate(slow, store, cache_timeout_s=0.02)
    started = asyncio.get_running_loop().time()
    result = await gate.filter_deck(deck())
    elapsed = asyncio.get_running_loop().time() - started

    assert result.source is GateSource.STORE
    assert result.removed == ("job03",)
    assert elapsed < 0.2, "the render waited on a cache it had already given up on"


# --------------------------------------------------------------- the last rung


async def test_both_down_serves_the_deck_and_marks_it_unverified() -> None:
    """The deliberate choice, and the honest one.

    A user with nothing to look at has lost more than a user shown one job that
    closed an hour ago, so the board is served. What makes that defensible
    rather than negligent is that the response says it was not verified, and
    the click-time preflight is still in front of every apply.
    """
    gate = LivenessGate(UnavailableCache(), UnavailableStore())

    result = await gate.filter_deck(deck())

    assert result.source is GateSource.UNFILTERED
    assert not result.verified
    assert len(result.items) == 10
    assert result.removed == ()


async def test_the_gate_never_raises_whatever_fails(caplog) -> None:
    """A dependency failure must never reach the caller as an exception: the
    render has nothing useful to do with it, and the alternative to a deck is
    an error page."""
    gate = LivenessGate(UnavailableCache(), UnavailableStore())
    result = await gate.filter_deck(deck())
    assert len(result.items) == 10


async def test_unavailability_is_logged_loudly_enough_to_alert_on(caplog) -> None:
    gate = LivenessGate(UnavailableCache(), UnavailableStore())
    with caplog.at_level("ERROR"):
        await gate.filter_deck(deck())
    assert any("unverified" in record.message for record in caplog.records)


# --------------------------------------------------------------- observability


async def test_a_short_deck_is_reported_on_the_response_and_in_the_log(caplog) -> None:
    cache = InMemoryLivenessCache()
    for i in range(1, 8):
        await cache.publish(f"job{i:02d}", closed_verdict())

    with caplog.at_level("WARNING"):
        result = await LivenessGate(cache, ReadOnlyStore()).filter_deck(deck())

    assert result.short == 3
    assert len(result.items) == 7
    assert any("short by 3" in record.message for record in caplog.records)


async def test_reserve_usage_is_visible() -> None:
    """Rising promotion counts mean decks are decaying faster than they are
    rebuilt — a staleness signal upstream of this system rather than in it."""
    cache = InMemoryLivenessCache()
    await cache.publish("job02", closed_verdict())
    await cache.publish("job05", closed_verdict())

    result = await LivenessGate(cache, ReadOnlyStore()).filter_deck(deck())

    assert result.promoted_count == 2


# --------------------------------------------------------------- freshness labels


async def test_freshness_labels_are_opt_in() -> None:
    """Off the hot path on purpose: knowing which jobs are UNCERTAIN needs
    their state, not just set membership, and that is a second round trip."""
    cache = InMemoryLivenessCache()
    await cache.publish("job01", JobVerdict(state=Liveness.UNCERTAIN, rule=RollupRule.NO_EVIDENCE))
    gate = LivenessGate(cache, ReadOnlyStore())

    plain = await gate.filter_deck(deck())
    assert all(item.freshness is None for item in plain.items)

    labelled = await gate.label_freshness(plain)
    assert labelled.items[0].freshness is not None
    assert labelled.items[0].freshness.state is Liveness.UNCERTAIN


async def test_missing_labels_do_not_cost_the_deck() -> None:
    gate = LivenessGate(UnavailableCache(), ReadOnlyStore())
    plain = await gate.filter_deck(deck())
    labelled = await gate.label_freshness(plain)
    assert len(labelled.items) == len(plain.items)


# --------------------------------------------------------------- cost shape


async def test_filtering_a_whole_deck_is_one_call_to_the_cache() -> None:
    """Fifteen membership checks at 0.3 ms each would be most of the render
    budget this component exists to protect."""
    calls: list[int] = []

    class Counting(InMemoryLivenessCache):
        async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
            calls.append(len(job_keys))
            return await super().closed_among(job_keys)

    await LivenessGate(Counting(), ReadOnlyStore()).filter_deck(deck())

    assert calls == [14]


async def test_the_gate_holds_no_per_user_state() -> None:
    """R2's whole mechanism. If the gate cached anything per deck or per user,
    a closure would have to invalidate it, and the cost of removal would scale
    with the number of users again."""
    gate = LivenessGate(InMemoryLivenessCache(), ReadOnlyStore())
    before = dict(vars(gate))
    for i in range(5):
        await gate.filter_deck([DeckItem(f"deck{i}-job", rank=1)])
    assert dict(vars(gate)) == before
