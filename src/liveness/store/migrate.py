"""Migrations: ordered `.sql` files, applied once, recorded in a table.

No Alembic.  There is one schema, it is small, and it is specified in
architecture.md §4 — a migration framework here buys autogeneration we do not
want (a diff against models is not a review of a migration) and branching
version graphs we will never have, in exchange for a dependency and a mental
model.  Forty lines read in full is cheaper than a tool understood in part.

What this does keep from a framework, because both prevent real damage:

* each file runs **inside a transaction**, so a half-applied schema is not a
  state the database can be left in;
* each file's checksum is stored, so editing a migration that has already run
  is caught rather than silently ignored.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

SCHEMA_DIR = Path(__file__).parent / "schema"

_MIGRATION_TABLE = """
CREATE TABLE IF NOT EXISTS schema_migration (
    version     TEXT PRIMARY KEY,
    checksum    TEXT        NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


class MigrationError(RuntimeError):
    """A migration was edited after it ran, or a file is unreadable."""


class _Connection(Protocol):
    async def execute(self, query: str, *args: object) -> object: ...
    async def fetch(self, query: str, *args: object) -> list[object]: ...
    def transaction(self) -> object: ...


def checksum(sql: str) -> str:
    """Of the content, with trailing whitespace normalised.

    Reformatting a migration should not be reported as tampering; changing what
    it does should.
    """
    normalised = "\n".join(line.rstrip() for line in sql.strip().splitlines())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:16]


def discover(directory: Path = SCHEMA_DIR) -> list[tuple[str, str]]:
    """`(version, sql)` for every migration, in lexical order.

    Lexical order is why files are named `001_`, `002_`: it makes the order a
    property of the filenames rather than of a table someone has to maintain.
    """
    files = sorted(directory.glob("*.sql"))
    if not files:
        raise MigrationError(f"no migrations found in {directory}")
    return [(path.stem, path.read_text()) for path in files]


async def apply_all(conn: _Connection, directory: Path = SCHEMA_DIR) -> list[str]:
    """Apply every migration not yet recorded.  Returns what it applied."""
    await conn.execute(_MIGRATION_TABLE)
    rows = await conn.fetch("SELECT version, checksum FROM schema_migration")
    applied = {row["version"]: row["checksum"] for row in rows}  # type: ignore[index]

    newly_applied: list[str] = []
    for version, sql in discover(directory):
        digest = checksum(sql)
        if version in applied:
            if applied[version] != digest:
                raise MigrationError(
                    f"{version} has changed since it was applied "
                    f"({applied[version]} -> {digest}). Migrations are history: "
                    "add a new file instead of editing one that has run."
                )
            continue

        async with conn.transaction():  # type: ignore[attr-defined]
            await conn.execute(sql)
            await conn.execute(
                "INSERT INTO schema_migration (version, checksum) VALUES ($1, $2)",
                version,
                digest,
            )
        logger.info("applied migration %s", version)
        newly_applied.append(version)

    return newly_applied
