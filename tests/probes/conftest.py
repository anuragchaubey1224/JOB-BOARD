"""Fixture loading. No test in this directory touches the network."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


@pytest.fixture
def html():
    def load(name: str) -> str:
        return (FIXTURES / "html" / name).read_text()

    return load


@pytest.fixture
def feed_payload():
    def load(name: str) -> object:
        return json.loads((FIXTURES / "ats" / name).read_text())

    return load
