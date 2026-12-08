"""Redis: a derived copy of one question.

The read path asks "which of these fifteen job keys are closed" and nothing
else, so that is the only thing kept hot.  One `SMISMEMBER` per render, no
join, no per-user state.

Persistence is off in `docker-compose.yml` on purpose.  This is a projection of
`job_liveness`; if it is lost the gate degrades to Postgres and the copy
rebuilds.  A cache that survives a restart with stale contents is worse than
one that comes back empty — the empty one is obviously empty.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime

from redis.asyncio import Redis

from liveness.domain.enums import Liveness
from liveness.domain.models import JobVerdict
from liveness.store.ports import CacheNotReady, Freshness

logger = logging.getLogger(__name__)


def connect(url: str) -> Redis:
    """`decode_responses=True` so job keys come back as `str`.

    Job keys are hex digests, so there is no binary payload to preserve and
    every caller would otherwise decode by hand.
    """
    return Redis.from_url(url, decode_responses=True)


class RedisLivenessCache:
    """Implements `ports.LivenessCache`."""

    def __init__(self, client: Redis, *, closed_set_key: str = "closed:v1") -> None:
        self._redis = client
        self._closed = closed_set_key
        # Set when the closed set has been built from truth, and lost whenever
        # Redis is.  Without it a restarted cache reports every job as open and
        # nothing falls back, because answering wrongly is not an error.
        self._ready = f"{closed_set_key}:ready"

    # -- read path ------------------------------------------------------- #

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        """The hot call.  One round trip for a whole deck.

        `SMISMEMBER` rather than a membership check per key: fifteen round
        trips at 0.3 ms each is 4.5 ms added to every render, which is most of
        the budget the gate is supposed to protect.
        """
        if not job_keys:
            return set()

        # Two commands, one round trip. Checking readiness separately would
        # double the cost of the only call on the render path.
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.exists(self._ready)
            pipe.smismember(self._closed, list(job_keys))
            ready, flags = await pipe.execute()

        if not ready:
            raise CacheNotReady(f"{self._closed} has not been built from truth")
        return {key for key, is_closed in zip(job_keys, flags, strict=True) if is_closed}

    async def freshness(self, job_keys: Sequence[str]) -> dict[str, Freshness]:
        """Labels for `UNCERTAIN` jobs (§5.1, step 5).

        Pipelined: this is a per-deck call, and the number of keys is small but
        never one.
        """
        if not job_keys:
            return {}
        async with self._redis.pipeline(transaction=False) as pipe:
            for key in job_keys:
                pipe.hgetall(f"live:{key}")
            results = await pipe.execute()

        out: dict[str, Freshness] = {}
        for key, payload in zip(job_keys, results, strict=True):
            if not payload:
                continue
            checked = payload.get("checked_at")
            out[key] = Freshness(
                state=Liveness(int(payload["state"])),
                checked_at=datetime.fromisoformat(checked) if checked else None,
            )
        return out

    # -- write path ------------------------------------------------------ #

    async def publish(self, job_key: str, verdict: JobVerdict) -> None:
        """Mirror one verdict.

        Idempotent in both directions, because reconciliation replays changes
        from a watermark and will re-send verdicts the cache already has.
        """
        now = datetime.now(UTC).isoformat()
        async with self._redis.pipeline(transaction=True) as pipe:
            if verdict.state is Liveness.CLOSED:
                pipe.sadd(self._closed, job_key)
            else:
                # A reopened job must leave the set, or a Tier-A feed listing it
                # again would never reach a user (§4.2, lazy reopening).
                pipe.srem(self._closed, job_key)
            pipe.hset(
                f"live:{job_key}",
                mapping={"state": int(verdict.state), "checked_at": now},
            )
            await pipe.execute()

    async def rebuild_closed(self, job_keys: Sequence[str]) -> None:
        """Replace the closed set wholesale, atomically.

        Built under a scratch key and renamed over the live one.  Mutating in
        place would mean the set is briefly missing most of its members, and
        every render during that window shows closed jobs — a rebuild meant to
        fix staleness would be the largest staleness event the system has.
        """
        scratch = f"{self._closed}:rebuilding"
        await self._redis.delete(scratch)
        if not job_keys:
            # RENAME needs a source key; an empty rebuild is a deletion. An
            # empty closed set is a legitimate state — it is only indis-
            # tinguishable from a cold one without the readiness marker.
            await self._redis.delete(self._closed)
        else:
            for start in range(0, len(job_keys), 10_000):
                await self._redis.sadd(scratch, *job_keys[start : start + 10_000])
            await self._redis.rename(scratch, self._closed)

        # Last, and only here. A `publish` does not make the cache ready: one
        # correct member says nothing about the other million.
        await self._redis.set(self._ready, datetime.now(UTC).isoformat())
        logger.info("rebuilt %s with %d members", self._closed, len(job_keys))
