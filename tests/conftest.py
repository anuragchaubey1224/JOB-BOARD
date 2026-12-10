"""Shared fixtures.

The autouse fixture matters more than it looks: `Settings` reads `.env` and the
real environment, so without isolation a developer's local `.env` would quietly
change what the tests assert.  Tests must describe the code, not the machine.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import asyncpg
import pytest
from redis.asyncio import Redis

from liveness.config import Settings
from liveness.store.pg import PostgresLivenessStore
from liveness.store.redis_cache import RedisLivenessCache

#: Truncated between tests rather than dropped: migrations run once, so what
#: the tests exercise is the schema as it is actually created, not one rebuilt
#: a hundred times by a path production never takes.
_TABLES = (
    "probe_log",
    "user_report",
    "deck_item",
    "job_liveness",
    "listing_liveness",
    "job",
    "source_policy",
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("LIVENESS_"):
            monkeypatch.delenv(key, raising=False)


#: Integration tests get their **own** database and their own Redis index.
#:
#: They used to share both with `make demo`, and the `store` fixture opens by
#: truncating every table — so running the suite silently destroyed whatever
#: the demo had just built. That is a bad half-hour to have ten minutes before
#: an interview, and it is also just wrong: a test that can delete another
#: process's data is not isolated.
TEST_DB_SUFFIX = "_test"
TEST_REDIS_DB = 1


def _test_dsn(dsn: str) -> str:
    base, _, name = dsn.rpartition("/")
    name, sep, query = name.partition("?")
    if name.endswith(TEST_DB_SUFFIX):
        return dsn
    return f"{base}/{name}{TEST_DB_SUFFIX}{sep}{query}"


def _test_redis_url(url: str) -> str:
    base, _, _index = url.rpartition("/")
    return f"{base}/{TEST_REDIS_DB}"


@pytest.fixture
def settings() -> Settings:
    """Defaults only — no `.env`, no inherited environment, and pointed at the
    test database rather than the one `make demo` and `make serve` use."""
    defaults = Settings(_env_file=None)
    return defaults.model_copy(
        update={
            "store": defaults.store.model_copy(
                update={
                    "postgres_dsn": _test_dsn(defaults.store.postgres_dsn),
                    "redis_url": _test_redis_url(defaults.store.redis_url),
                }
            )
        }
    )


# --------------------------------------------------------------- integration
#
# Function-scoped and torn down each time. A session-scoped pool would be
# faster and would also share an event loop across tests, which is the usual
# way an async suite starts failing in an order-dependent way nobody can
# reproduce.


async def _ensure_database(dsn: str) -> None:
    """Create the test database if it is not there yet.

    Done here rather than in docker-compose so a fresh checkout needs no extra
    step: `make up && make test-int` works, and the demo database is never
    touched.
    """
    base, _, name = dsn.rpartition("/")
    name = name.partition("?")[0]
    admin = await asyncpg.connect(f"{base}/postgres")
    try:
        exists = await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            await admin.execute(f'CREATE DATABASE "{name}"')
    finally:
        await admin.close()


@pytest.fixture
async def pool(settings: Settings) -> AsyncIterator[asyncpg.Pool]:
    try:
        await _ensure_database(settings.store.postgres_dsn)
        created = await asyncpg.create_pool(settings.store.postgres_dsn, min_size=1, max_size=8)
    except OSError as exc:  # pragma: no cover - depends on the machine
        pytest.skip(f"postgres unavailable: {exc}. Run `make up`.")
    assert created is not None
    try:
        yield created
    finally:
        await created.close()


@pytest.fixture
async def store(pool: asyncpg.Pool) -> AsyncIterator[PostgresLivenessStore]:
    instance = PostgresLivenessStore(pool)
    await instance.migrate()
    await pool.execute(f"TRUNCATE {', '.join(_TABLES)} RESTART IDENTITY CASCADE")
    yield instance


@pytest.fixture
async def redis_client(settings: Settings) -> AsyncIterator[Redis]:
    client = Redis.from_url(settings.store.redis_url, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:  # pragma: no cover - depends on the machine
        await client.aclose()
        pytest.skip(f"redis unavailable: {exc}. Run `make up`.")
    await client.flushdb()
    try:
        yield client
    finally:
        await client.aclose()


@pytest.fixture
async def redis_cache(redis_client: Redis) -> RedisLivenessCache:
    return RedisLivenessCache(redis_client, closed_set_key="closed:test")
