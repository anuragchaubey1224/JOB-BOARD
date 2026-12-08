"""Storage: Postgres is the truth, Redis is a derived copy of one question.

The seam that matters is `LivenessWriter.apply`.  A verdict changes one listing
row, re-decides one job, and — if and only if the job's verdict moved — adds or
removes one Redis set member.  That last step is the whole of R2: a job vanishes
from one deck or from a hundred thousand for the same cost, because there is no
per-user liveness state to fan out to.
"""

from liveness.store.memory import InMemoryLivenessCache, ReadOnlyStore, UnavailableCache
from liveness.store.migrate import MigrationError, apply_all
from liveness.store.pg import PostgresLivenessStore
from liveness.store.pg import connect as connect_postgres
from liveness.store.ports import (
    CacheNotReady,
    Freshness,
    LivenessCache,
    LivenessStore,
    VerdictApplied,
)
from liveness.store.redis_cache import RedisLivenessCache
from liveness.store.redis_cache import connect as connect_redis
from liveness.store.writer import LivenessWriter

__all__ = [
    "CacheNotReady",
    "Freshness",
    "InMemoryLivenessCache",
    "LivenessCache",
    "LivenessStore",
    "LivenessWriter",
    "MigrationError",
    "PostgresLivenessStore",
    "ReadOnlyStore",
    "RedisLivenessCache",
    "UnavailableCache",
    "VerdictApplied",
    "apply_all",
    "connect_postgres",
    "connect_redis",
]
