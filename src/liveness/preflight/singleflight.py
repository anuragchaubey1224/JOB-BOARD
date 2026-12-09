"""One in-flight probe per listing; everyone else waits for it.

**This is insurance, not an optimisation, and the distinction is the point.**
§5.6 measured the collision: the hottest job in the corpus draws ~4,770
clicks/day, which is 0.055/second, so two users clicking it inside the same
probe window happens about 0.1% of the time.  Coalescing therefore saves
almost nothing on an ordinary day.

What it does is bound the tail.  The ordinary day is not when it matters — a
job going viral, a retry storm from a flaky client, or a source that has
slowed to several seconds a request are, and in each the arrival rate is not
0.055/second.  It is a dozen lines to stop a slow source turning a popular
job into a self-inflicted load test, and it would be dishonest to present it
as a saving.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

T = TypeVar("T")


class SingleFlight:
    """Deduplicates concurrent calls by key.

    Not an async context manager and not a cache: nothing is retained after
    the call completes.  The entry exists only while the work is in flight,
    which is what makes this safe to use on a result that must never be
    served stale.
    """

    __slots__ = ("_inflight",)

    def __init__(self) -> None:
        self._inflight: dict[str, asyncio.Task[Any]] = {}

    def inflight(self) -> int:
        return len(self._inflight)

    async def do(self, key: str, work: Callable[[], Awaitable[T]]) -> tuple[T, bool]:
        """Run `work`, or join the call already running for `key`.

        Returns `(result, joined)` — `joined` is True for a follower, so the
        caller can count collisions rather than assume them.

        A failure propagates to every waiter. That is deliberate: the
        alternative is for followers to retry silently, which turns one failed
        probe on a struggling source into N at the moment it can least afford
        it.
        """
        existing = self._inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing), True

        task: asyncio.Task[T] = asyncio.create_task(work())
        self._inflight[key] = task
        # Cleared by the task itself rather than by this caller's `finally`.
        # If the leader's caller is cancelled, the work carries on under the
        # shield; clearing the key there would let the next click start a
        # second probe of the same listing while the first is still running.
        task.add_done_callback(self._release(key))
        return await asyncio.shield(task), False

    def _release(self, key: str) -> Callable[[asyncio.Task[object]], None]:
        def done(task: asyncio.Task[object]) -> None:
            if self._inflight.get(key) is task:
                del self._inflight[key]

        return done
