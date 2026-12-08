"""Integration smoke test: the containers are where the configuration says.

Deliberately uses only the standard library.  A Postgres or Redis client is a
dependency of Part 2, and pulling one in here would mean Part 0 could not be
checked out and run on its own.

What this catches is drift, which is the realistic failure: someone edits the
port in `docker-compose.yml`, the default DSN in `config.py` keeps pointing at
the old one, and the first sign is a connection error inside unrelated work.
"""

from __future__ import annotations

import socket
from urllib.parse import urlparse

import pytest

from liveness.config import Settings

pytestmark = pytest.mark.integration


def _endpoint(url: str, default_port: int) -> tuple[str, int]:
    parsed = urlparse(url)
    return parsed.hostname or "localhost", parsed.port or default_port


def _reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@pytest.mark.parametrize(
    ("name", "attribute", "default_port"),
    [("postgres", "postgres_dsn", 5432), ("redis", "redis_url", 6379)],
)
def test_configured_endpoint_is_listening(name: str, attribute: str, default_port: int) -> None:
    store = Settings(_env_file=None).store
    host, port = _endpoint(getattr(store, attribute), default_port)
    assert _reachable(host, port), f"{name} not reachable at {host}:{port} — run `make up`"


def test_ports_are_non_default_so_nothing_local_is_shadowed() -> None:
    """A developer's own Postgres on 5432 would otherwise be silently used, and
    the tests would pass against the wrong database."""
    store = Settings(_env_file=None).store
    assert _endpoint(store.postgres_dsn, 5432)[1] == 55432
    assert _endpoint(store.redis_url, 6379)[1] == 56379
