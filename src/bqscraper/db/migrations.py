"""Numbered, checksummed PostgreSQL migrations."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg import Connection
from psycopg.pq import TransactionStatus

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
_FILENAME = re.compile(r"(?P<version>\d{4,})_(?P<name>[a-z][a-z0-9_]*)\.sql\Z")
_NO_TRANSACTION = "-- migrate:no-transaction"
_ADVISORY_LOCK_KEY = 1_112_625_987
_CREATE_HISTORY = """
CREATE TABLE IF NOT EXISTS schema_migration (
    version integer PRIMARY KEY,
    name text NOT NULL,
    checksum char(64) NOT NULL,
    transactional boolean NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT now()
)
"""
_READ_HISTORY = """
SELECT version, name, checksum, transactional
FROM schema_migration
ORDER BY version
"""
_RECORD_MIGRATION = """
INSERT INTO schema_migration (version, name, checksum, transactional)
VALUES (%s, %s, %s, %s)
"""


class MigrationError(RuntimeError):
    """A migration set is invalid or disagrees with the applied database history."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    path: Path
    sql: str
    checksum: str
    transactional: bool


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> tuple[Migration, ...]:
    if not directory.is_dir():
        raise MigrationError(f"migration directory does not exist: {directory}")

    migrations: list[Migration] = []
    seen_versions: set[int] = set()
    for path in directory.glob("*.sql"):
        match = _FILENAME.fullmatch(path.name)
        if match is None:
            raise MigrationError(f"invalid migration filename: {path.name}")
        version = int(match.group("version"))
        if version in seen_versions:
            raise MigrationError(f"duplicate migration version: {version}")
        seen_versions.add(version)

        raw = path.read_bytes()
        try:
            migration_sql = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MigrationError(f"migration is not UTF-8: {path.name}") from exc
        if not migration_sql.strip():
            raise MigrationError(f"migration is empty: {path.name}")

        lines = migration_sql.splitlines()
        first_nonempty = next(
            (index for index, line in enumerate(lines) if line.strip()),
            None,
        )
        marker_lines = [
            index for index, line in enumerate(lines) if line.strip() == _NO_TRANSACTION
        ]
        if marker_lines and marker_lines[0] != first_nonempty:
            raise MigrationError(
                f"{_NO_TRANSACTION} must be the first non-empty line in {path.name}"
            )
        migrations.append(
            Migration(
                version=version,
                name=match.group("name"),
                path=path,
                sql=migration_sql,
                checksum=hashlib.sha256(raw).hexdigest(),
                transactional=not marker_lines,
            )
        )

    migrations.sort(key=lambda migration: migration.version)
    if migrations and [migration.version for migration in migrations] != list(
        range(1, len(migrations) + 1)
    ):
        raise MigrationError("migration version sequence must start at 0001 and have no gaps")
    return tuple(migrations)


def apply_migrations(
    connection: Connection[Any], directory: Path = MIGRATIONS_DIR
) -> tuple[int, ...]:
    migrations = discover_migrations(directory)
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise MigrationError("connection must be idle before applying migrations")

    was_autocommit = connection.autocommit
    if not was_autocommit:
        connection.autocommit = True
    try:
        connection.execute("SELECT pg_advisory_lock(%s)", (_ADVISORY_LOCK_KEY,))
        try:
            with connection.transaction():
                connection.execute(_CREATE_HISTORY)
                applied_rows = connection.execute(_READ_HISTORY).fetchall()
            applied = {
                int(version): (str(name), str(checksum).strip(), bool(transactional))
                for version, name, checksum, transactional in applied_rows
            }
            known_versions = {migration.version for migration in migrations}
            unknown_versions = sorted(set(applied) - known_versions)
            if unknown_versions:
                raise MigrationError(
                    f"database has migrations absent from source: {unknown_versions}"
                )

            for migration in migrations:
                prior = applied.get(migration.version)
                if prior is not None and prior != (
                    migration.name,
                    migration.checksum,
                    migration.transactional,
                ):
                    raise MigrationError(
                        f"migration {migration.version:04d} checksum or name mismatch"
                    )

            latest_applied = max(applied, default=0)
            if any(
                migration.version not in applied and migration.version < latest_applied
                for migration in migrations
            ):
                raise MigrationError("an unapplied migration precedes an applied migration")

            new_versions: list[int] = []
            for migration in migrations:
                if migration.version in applied:
                    continue
                if migration.transactional:
                    with connection.transaction():
                        connection.execute(migration.sql, prepare=False)
                        _record(connection, migration)
                else:
                    connection.execute(migration.sql, prepare=False)
                    with connection.transaction():
                        _record(connection, migration)
                new_versions.append(migration.version)
            return tuple(new_versions)
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_LOCK_KEY,))
    finally:
        if not was_autocommit:
            connection.autocommit = False


def _record(connection: Connection[Any], migration: Migration) -> None:
    connection.execute(
        _RECORD_MIGRATION,
        (migration.version, migration.name, migration.checksum, migration.transactional),
    )
