"""In-memory implementations, for tests that must run without Docker.

`InMemoryLivenessCache` is a complete `LivenessCache`.  It exists so Part 3's
gate — and the question "what does the read path do when the cache is empty or
wrong" — can be tested from a clean checkout, and so the contract tests have a
second implementation to run against.  A protocol with one implementation is a
class with extra steps.

There is deliberately **no in-memory `LivenessStore`**.  Writing one would mean
a second implementation of `apply_verdict`'s orchestration — listing update,
rollup, verdict, log — which is the same mistake as putting the rollup in SQL:
two versions of the thing that decides whether a job disappears, only one of
which has the truth table.  Tests that need the writer use Postgres and are
marked `integration`.

`ReadOnlyStore` covers the narrow case the gate's fallback needs, and does not
pretend to be more than that.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from liveness.domain.enums import Liveness
from liveness.domain.models import JobVerdict
from liveness.store.ports import CacheNotReady, Freshness


class InMemoryLivenessCache:
    """Implements `ports.LivenessCache`."""

    def __init__(self, *, ready: bool = True) -> None:
        self._closed: set[str] = set()
        self._live: dict[str, Freshness] = {}
        # Defaults to ready because a test double is constructed with intent,
        # unlike a Redis that came back from a restart. `ready=False` is how
        # the cold-cache path is exercised.
        self._is_ready = ready

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        if not self._is_ready:
            raise CacheNotReady("in-memory cache has not been built from truth")
        return {key for key in job_keys if key in self._closed}

    async def freshness(self, job_keys: Sequence[str]) -> dict[str, Freshness]:
        return {key: self._live[key] for key in job_keys if key in self._live}

    async def publish(self, job_key: str, verdict: JobVerdict) -> None:
        if verdict.state is Liveness.CLOSED:
            self._closed.add(job_key)
        else:
            self._closed.discard(job_key)
        self._live[job_key] = Freshness(state=verdict.state, checked_at=datetime.now(UTC))

    async def rebuild_closed(self, job_keys: Sequence[str]) -> None:
        self._closed = set(job_keys)
        self._is_ready = True


class ReadOnlyStore:
    """The part of `LivenessStore` the gate falls back to, and no more."""

    def __init__(self, verdicts: dict[str, JobVerdict] | None = None) -> None:
        self.verdicts: dict[str, JobVerdict] = verdicts or {}

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        return {
            key
            for key in job_keys
            if (v := self.verdicts.get(key)) is not None and v.state is Liveness.CLOSED
        }

    async def job_verdict(self, job_key: str) -> JobVerdict | None:
        return self.verdicts.get(job_key)


class UnavailableCache:
    """A cache that is down.  Every call raises.

    Principle P6 says the system degrades rather than blocks, and that is only
    a claim until there is something to degrade *from* in a test.
    """

    class Unavailable(RuntimeError):
        pass

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        raise self.Unavailable("cache unavailable")

    async def freshness(self, job_keys: Sequence[str]) -> dict[str, Freshness]:
        raise self.Unavailable("cache unavailable")

    async def publish(self, job_key: str, verdict: JobVerdict) -> None:
        raise self.Unavailable("cache unavailable")

    async def rebuild_closed(self, job_keys: Sequence[str]) -> None:
        raise self.Unavailable("cache unavailable")
