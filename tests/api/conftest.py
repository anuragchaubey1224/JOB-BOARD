"""An app wired to in-process doubles, driven over ASGI with no server."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient
from tests.doubles import NOW, RecordingStore, ScriptedFetcher, policy

from liveness.api.app import create_app
from liveness.api.runtime import Runtime, Tuning
from liveness.config import Settings
from liveness.domain.enums import Liveness, RollupRule
from liveness.domain.models import JobVerdict
from liveness.gate.gate import LivenessGate
from liveness.preflight.service import PreflightService
from liveness.store.memory import InMemoryLivenessCache
from liveness.store.writer import LivenessWriter


def runtime_for(store: RecordingStore, fetcher: ScriptedFetcher) -> Runtime:
    cache = InMemoryLivenessCache()
    writer = LivenessWriter(store, cache)
    tuning = Tuning(policies={"linkedin": policy("linkedin")}, k={"linkedin": 500_000.0})
    return Runtime(
        settings=Settings(_env_file=None),
        store=store,
        cache=cache,
        writer=writer,
        gate=LivenessGate(cache, store, jobs_shown=3),
        preflight=PreflightService(
            store,
            writer,
            fetcher,
            k_for=tuning.k_for,
            policies=tuning.policy_for,
            jitter=lambda: 0.0,
        ),
        tuning=tuning,
    )


@pytest.fixture
def fake_store() -> RecordingStore:
    """Named to stay out of the way of the root conftest's `store`, which is
    the real Postgres one the integration suite in this directory needs."""
    return RecordingStore([])


@pytest.fixture
def fetcher() -> ScriptedFetcher:
    return ScriptedFetcher()


@pytest.fixture
def runtime(fake_store, fetcher) -> Runtime:
    return runtime_for(fake_store, fetcher)


@pytest.fixture
def close_job(runtime: Runtime):
    """Close a job the way the system does: truth first, then the cache.

    A test that only set the store's state would silently pass against a gate
    that never consults it — the cache answers first, and an empty ready cache
    says "nothing is closed" perfectly successfully.
    """

    async def close(job_key: str) -> None:
        runtime.store.state[job_key] = Liveness.CLOSED
        await runtime.cache.publish(
            job_key,
            JobVerdict(state=Liveness.CLOSED, rule=RollupRule.ATS_AUTHORITY, closed_at=NOW),
        )

    return close


@pytest.fixture
async def client(runtime: Runtime) -> AsyncIterator[AsyncClient]:
    app = create_app(runtime=runtime)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://liveness.test") as c:
        yield c
