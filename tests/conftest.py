"""Shared fixtures.

The autouse fixture matters more than it looks: `Settings` reads `.env` and the
real environment, so without isolation a developer's local `.env` would quietly
change what the tests assert.  Tests must describe the code, not the machine.
"""

from __future__ import annotations

import os

import pytest

from liveness.config import Settings


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.startswith("LIVENESS_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def settings() -> Settings:
    """Defaults only — no `.env`, no inherited environment."""
    return Settings(_env_file=None)
