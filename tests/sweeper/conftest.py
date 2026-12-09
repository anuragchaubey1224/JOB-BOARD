"""Fixtures for the sweeper suite. The doubles are in `tests/doubles.py`,
shared with the preflight suite, which drives the same collaborators."""

from __future__ import annotations

import pytest

from liveness.store.memory import InMemoryLivenessCache
from liveness.store.writer import LivenessWriter


@pytest.fixture
def cache() -> InMemoryLivenessCache:
    return InMemoryLivenessCache()


@pytest.fixture
def writer_for(cache):
    def build(store) -> LivenessWriter:
        return LivenessWriter(store, cache)

    return build
