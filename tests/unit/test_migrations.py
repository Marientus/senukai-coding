import hashlib

import pytest

from bqscraper.db.migrations import MigrationError, discover_migrations


def test_discover_migrations_sorts_checksums_and_transaction_mode(tmp_path) -> None:
    first = b"CREATE TABLE first_table (id integer);\n"
    second = (
        b"-- migrate:no-transaction\nCREATE INDEX CONCURRENTLY first_idx ON first_table (id);\n"
    )
    (tmp_path / "0002_add_index.sql").write_bytes(second)
    (tmp_path / "0001_create_table.sql").write_bytes(first)

    migrations = discover_migrations(tmp_path)

    assert [migration.version for migration in migrations] == [1, 2]
    assert [migration.name for migration in migrations] == ["create_table", "add_index"]
    assert migrations[0].checksum == hashlib.sha256(first).hexdigest()
    assert migrations[0].transactional is True
    assert migrations[1].transactional is False


def test_discover_migrations_rejects_non_numbered_sql(tmp_path) -> None:
    (tmp_path / "create_table.sql").write_text("CREATE TABLE example (id integer);")

    with pytest.raises(MigrationError, match="filename"):
        discover_migrations(tmp_path)


def test_discover_migrations_rejects_number_gaps(tmp_path) -> None:
    (tmp_path / "0001_first.sql").write_text("SELECT 1;")
    (tmp_path / "0003_third.sql").write_text("SELECT 3;")

    with pytest.raises(MigrationError, match="sequence"):
        discover_migrations(tmp_path)


def test_no_transaction_marker_must_be_first_nonempty_line(tmp_path) -> None:
    (tmp_path / "0001_invalid_marker.sql").write_text(
        "SELECT 1;\n-- migrate:no-transaction\nSELECT 2;\n"
    )

    with pytest.raises(MigrationError, match="first non-empty line"):
        discover_migrations(tmp_path)
