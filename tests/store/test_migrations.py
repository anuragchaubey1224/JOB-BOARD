"""Migrations are history. The tests say so in both senses."""

from __future__ import annotations

from pathlib import Path

import pytest

from liveness.store.migrate import MigrationError, apply_all, checksum, discover


def test_migrations_are_discovered_in_lexical_order() -> None:
    """Numeric prefixes make the order a property of the filenames rather than
    of a table someone has to keep correct."""
    versions = [version for version, _sql in discover()]
    assert versions == sorted(versions)
    assert versions[0].startswith("001")


def test_checksum_ignores_reformatting_but_not_meaning() -> None:
    """Tidying a migration should not be reported as tampering; changing what
    it does should."""
    original = "CREATE TABLE t (id INT);\n"
    assert checksum(original) == checksum("  CREATE TABLE t (id INT);   \n\n")
    assert checksum(original) != checksum("CREATE TABLE t (id BIGINT);\n")


def test_an_empty_directory_fails_rather_than_silently_doing_nothing(tmp_path: Path) -> None:
    with pytest.raises(MigrationError, match="no migrations"):
        discover(tmp_path)


@pytest.mark.integration
async def test_applying_twice_applies_nothing_the_second_time(pool) -> None:
    async with pool.acquire() as conn:
        await apply_all(conn)
        assert await apply_all(conn) == []


@pytest.mark.integration
async def test_editing_an_applied_migration_is_caught(pool, tmp_path: Path) -> None:
    """The failure this prevents: a migration edited after it ran leaves every
    deployed database on the old shape while the file claims the new one, and
    nothing reports a problem until something unrelated breaks.

    Run inside a throwaway Postgres schema. The alternative — dropping
    `schema_migration` in the shared one — leaves the real tables in place with
    no record that they were created, and the next test to migrate fails on a
    table that already exists. A test that corrupts the fixture it borrowed is
    worse than no test.
    """
    migration = tmp_path / "001_initial.sql"
    migration.write_text("CREATE TABLE tamper_check (id INT);")

    async with pool.acquire() as conn:
        await conn.execute("CREATE SCHEMA IF NOT EXISTS migration_sandbox")
        try:
            await conn.execute("SET search_path TO migration_sandbox")
            await apply_all(conn, tmp_path)

            migration.write_text("CREATE TABLE tamper_check (id BIGINT);")
            with pytest.raises(MigrationError, match="has changed since it was applied"):
                await apply_all(conn, tmp_path)
        finally:
            await conn.execute("SET search_path TO public")
            await conn.execute("DROP SCHEMA IF EXISTS migration_sandbox CASCADE")
