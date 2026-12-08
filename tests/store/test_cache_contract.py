"""One suite, two implementations.

The in-memory cache exists so Part 3 can be tested without Docker, and that is
only worth anything if it behaves like the real one. Running the same tests
against both is what keeps the protocol from quietly becoming Redis-shaped —
or the fake from quietly becoming more forgiving.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from liveness.domain.enums import Liveness, RollupRule
from liveness.domain.models import JobVerdict
from liveness.store.memory import InMemoryLivenessCache
from liveness.store.ports import CacheNotReady

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

CLOSED = JobVerdict(
    state=Liveness.CLOSED, rule=RollupRule.ATS_AUTHORITY, decided_by="gh:1", closed_at=NOW
)
OPEN = JobVerdict(state=Liveness.OPEN, rule=RollupRule.FRESH_OPEN_LISTING, decided_by="li:2")
UNCERTAIN = JobVerdict(state=Liveness.UNCERTAIN, rule=RollupRule.NO_EVIDENCE)


@pytest.fixture(
    params=[
        pytest.param("memory", id="memory"),
        pytest.param("redis", id="redis", marks=pytest.mark.integration),
    ]
)
def cache(request: pytest.FixtureRequest):
    """A cache as it comes up: reachable, not yet built from truth.

    Marking only the redis parameter keeps `make test` runnable with nothing
    running, while `make test-int` exercises both.
    """
    if request.param == "memory":
        return InMemoryLivenessCache(ready=False)
    return request.getfixturevalue("redis_cache")


class TestColdCache:
    """The state a cache is in after a restart, and the one that is easiest to
    get wrong, because it does not look like a failure."""

    async def test_a_cold_cache_refuses_to_answer(self, cache) -> None:
        """The sharpest thing the two implementations must agree on.

        An empty closed set and an unknown one look identical, and only one of
        them means "no jobs are closed". A cache that answers "nothing is
        closed" after a restart is not unavailable — it is confidently wrong,
        and nothing falls back, because answering wrongly is not an error.
        """
        with pytest.raises(CacheNotReady):
            await cache.closed_among(["job1"])

    async def test_publishing_one_verdict_does_not_make_it_ready(self, cache) -> None:
        """One correct member says nothing about the other million."""
        await cache.publish("job1", CLOSED)
        with pytest.raises(CacheNotReady):
            await cache.closed_among(["job1"])

    async def test_an_empty_rebuild_is_a_legitimate_state(self, cache) -> None:
        """Nothing closed yet is a real answer, and after a rebuild the cache
        is entitled to give it."""
        await cache.rebuild_closed([])
        assert await cache.closed_among(["job1"]) == set()


class TestCacheContract:
    @pytest.fixture(autouse=True)
    async def _built(self, cache) -> None:
        """Production builds the cache from truth at startup; so does this."""
        await cache.rebuild_closed([])

    async def test_an_unknown_key_is_not_closed(self, cache) -> None:
        """Absence from the closed set means "not known to be closed", and the
        gate must show it. Failing closed here would empty decks whenever the
        cache was cold."""
        assert await cache.closed_among(["nothing"]) == set()

    async def test_publishing_closed_adds_it_to_the_set(self, cache) -> None:
        await cache.publish("job1", CLOSED)
        assert await cache.closed_among(["job1", "job2"]) == {"job1"}

    async def test_publishing_open_removes_it_again(self, cache) -> None:
        """A reopened job must leave the set, or a feed listing it again would
        never reach a user (§4.2, lazy reopening)."""
        await cache.publish("job1", CLOSED)
        await cache.publish("job1", OPEN)
        assert await cache.closed_among(["job1"]) == set()

    async def test_publishing_uncertain_does_not_hide_the_job(self, cache) -> None:
        """UNCERTAIN is shown, with a freshness label. Hiding it would turn
        every probe failure into a removal."""
        await cache.publish("job1", UNCERTAIN)
        assert await cache.closed_among(["job1"]) == set()

    async def test_publishing_is_idempotent(self, cache) -> None:
        """Reconciliation replays from a watermark and will re-send verdicts
        the cache already holds."""
        for _ in range(3):
            await cache.publish("job1", CLOSED)
        assert await cache.closed_among(["job1"]) == {"job1"}

    async def test_an_empty_query_costs_nothing(self, cache) -> None:
        assert await cache.closed_among([]) == set()

    async def test_a_whole_deck_is_one_question(self, cache) -> None:
        deck = [f"job{i}" for i in range(15)]
        await cache.publish("job3", CLOSED)
        await cache.publish("job11", CLOSED)
        assert await cache.closed_among(deck) == {"job3", "job11"}

    async def test_freshness_is_recorded_for_labelling(self, cache) -> None:
        await cache.publish("job1", UNCERTAIN)
        labels = await cache.freshness(["job1", "job2"])
        assert labels["job1"].state is Liveness.UNCERTAIN
        assert labels["job1"].checked_at is not None
        assert "job2" not in labels

    async def test_rebuild_replaces_the_set_wholesale(self, cache) -> None:
        await cache.publish("stale", CLOSED)
        await cache.rebuild_closed(["fresh1", "fresh2"])
        assert await cache.closed_among(["stale", "fresh1", "fresh2"]) == {"fresh1", "fresh2"}

    async def test_rebuilding_to_empty_clears_the_set(self, cache) -> None:
        await cache.publish("job1", CLOSED)
        await cache.rebuild_closed([])
        assert await cache.closed_among(["job1"]) == set()
