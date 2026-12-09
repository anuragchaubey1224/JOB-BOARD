"""Fixtures for the preflight suite. Doubles are in `tests/doubles.py`."""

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
