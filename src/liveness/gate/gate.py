"""The read path: one question, asked once, with somewhere to fall back to.

This is the component that answers the problem statement. Everything else in
the system exists to make the answer it reads correct; this is where a closed
job stops being shown.

Two properties it has to keep, and they pull in opposite directions:

* **it must not block.** A render is on a 300-800 ms budget and the gate is one
  step in it, so every dependency is called with a timeout and every failure
  has a next rung. A cache that hangs is the common failure, not one that
  refuses connections, so a timeout matters more than an exception handler.
* **it must not fail closed.** Returning an empty board because a dependency is
  unavailable is a worse outcome than the one this system was built to prevent:
  a user with nothing to look at has lost more than a user shown one job that
  closed an hour ago.

The ladder below is the resolution, and the last rung is deliberately visible
in the response rather than silent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from liveness.gate.models import DeckItem, GatedDeck, GateSource, ShownJob
from liveness.gate.selection import select
from liveness.store.ports import CacheNotReady, Freshness, LivenessCache, LivenessStore

logger = logging.getLogger(__name__)

#: Ceilings, not expectations. The cache answers in well under a millisecond;
#: these exist so that when it does not, the render continues without it.
#: Generous enough that a slow-but-working dependency is still used, tight
#: enough that neither can spend the whole render budget.
DEFAULT_CACHE_TIMEOUT_S = 0.05
DEFAULT_STORE_TIMEOUT_S = 0.25


class LivenessGate:
    """Filters a precomputed deck against the shared liveness verdict.

    Holds no per-user state and performs no network probe. The entire cost of
    hiding a closed job from every user who has it is one set-membership test
    per render, which is why R2 does not scale with the number of users.
    """

    def __init__(
        self,
        cache: LivenessCache,
        store: LivenessStore,
        *,
        jobs_shown: int = 10,
        cache_timeout_s: float = DEFAULT_CACHE_TIMEOUT_S,
        store_timeout_s: float = DEFAULT_STORE_TIMEOUT_S,
    ) -> None:
        self._cache = cache
        self._store = store
        self._jobs_shown = jobs_shown
        self._cache_timeout_s = cache_timeout_s
        self._store_timeout_s = store_timeout_s

    async def filter_deck(self, items: Sequence[DeckItem]) -> GatedDeck:
        """Drop closed jobs, promote reserves, say where the answer came from."""
        if not items:
            return GatedDeck(items=(), removed=(), source=GateSource.CACHE)

        job_keys = [item.job_key for item in items]
        closed, source = await self._closed_among(job_keys)
        shown, removed, short = select(items, closed, jobs_shown=self._jobs_shown)

        if short:
            # The reserve was exhausted. Worth a log line because it is the
            # only moment the information exists: by the time anyone looks at
            # the deck, a short deck and a small deck are indistinguishable.
            logger.warning("deck short by %d after removing %d closed jobs", short, len(removed))

        return GatedDeck(items=shown, removed=removed, source=source, short=short)

    async def _closed_among(self, job_keys: Sequence[str]) -> tuple[set[str], GateSource]:
        """The ladder.

        Each rung is tried with a timeout and falls through on any failure.
        The rungs are ordered by latency, not by authority — Postgres is the
        authority, and it is second precisely because the cache is a faithful
        copy of it and an order of magnitude faster to ask.
        """
        try:
            closed = await asyncio.wait_for(
                self._cache.closed_among(job_keys), self._cache_timeout_s
            )
            return set(closed), GateSource.CACHE
        except CacheNotReady:
            # Reachable, but empty after a restart. Separated from the failure
            # case because the remedy is different: this one needs a rebuild,
            # not an incident.
            logger.warning("liveness cache is cold; falling back to store")
        except Exception as exc:
            # Deliberately broad. A timeout, a refused connection and a
            # protocol error are the same event from here: the cache did not
            # answer in time, and the render has somewhere else to go.
            logger.warning("liveness cache unavailable (%r); falling back to store", exc)

        try:
            closed = await asyncio.wait_for(
                self._store.closed_among(job_keys), self._store_timeout_s
            )
            return set(closed), GateSource.STORE
        except Exception as exc:
            # Neither store answered. The strong guarantee is suspended, and
            # the response says so rather than pretending: `GatedDeck.verified`
            # is False, and the click-time preflight (§5.4) remains a second,
            # independent line of defence before a user applies to anything.
            logger.error(
                "liveness unavailable (%s); serving %d jobs unverified",
                exc,
                len(job_keys),
                extra={"alert": "liveness_unavailable"},
            )
            return set(), GateSource.UNFILTERED

    async def label_freshness(self, deck: GatedDeck) -> GatedDeck:
        """Attach freshness labels (§5.1, step 5).

        **Opt-in, and off the hot path on purpose.** Knowing which jobs are
        UNCERTAIN needs their state, not just their membership of the closed
        set, which is a second round trip. It is worth paying only where the
        interface actually shows a freshness hint, so it is a separate call
        rather than something `filter_deck` does for every render.
        """
        if not deck.items:
            return deck
        try:
            labels: dict[str, Freshness] = await asyncio.wait_for(
                self._cache.freshness([item.job_key for item in deck.items]),
                self._cache_timeout_s,
            )
        except Exception as exc:
            logger.warning("freshness labels unavailable (%s); serving without", exc)
            return deck

        return GatedDeck(
            items=tuple(
                ShownJob(
                    job_key=item.job_key,
                    rank=item.rank,
                    promoted=item.promoted,
                    freshness=labels.get(item.job_key),
                )
                for item in deck.items
            ),
            removed=deck.removed,
            source=deck.source,
            short=deck.short,
        )
