import psycopg
import pytest

from bqscraper.db.migrations import MigrationError, apply_migrations

pytestmark = pytest.mark.db


def test_migrations_apply_in_order_and_are_idempotent(postgres_empty_connection, tmp_path) -> None:
    (tmp_path / "0001_create_widget.sql").write_text(
        "CREATE TABLE widget (id integer PRIMARY KEY);\n"
    )
    (tmp_path / "0002_add_widget_index.sql").write_text(
        "-- migrate:no-transaction\nCREATE INDEX CONCURRENTLY widget_id_idx ON widget (id);\n"
    )

    assert apply_migrations(postgres_empty_connection, tmp_path) == (1, 2)
    assert apply_migrations(postgres_empty_connection, tmp_path) == ()
    assert postgres_empty_connection.execute(
        "SELECT version, transactional FROM schema_migration ORDER BY version"
    ).fetchall() == [(1, True), (2, False)]
    assert postgres_empty_connection.execute("SELECT to_regclass('widget_id_idx')").fetchone() == (
        "widget_id_idx",
    )
    postgres_empty_connection.commit()

    (tmp_path / "0001_create_widget.sql").write_text(
        "CREATE TABLE widget (id integer, name text);\n"
    )
    with pytest.raises(MigrationError, match="checksum"):
        apply_migrations(postgres_empty_connection, tmp_path)


def test_failed_transactional_migration_rolls_back_ddl_and_record(
    postgres_empty_connection, tmp_path
) -> None:
    (tmp_path / "0001_failure.sql").write_text(
        "CREATE TABLE should_rollback (id integer);\nSELECT 1 / 0;\n"
    )

    with pytest.raises(psycopg.errors.DivisionByZero):
        apply_migrations(postgres_empty_connection, tmp_path)

    assert postgres_empty_connection.execute(
        "SELECT to_regclass('should_rollback')"
    ).fetchone() == (None,)
    assert (
        postgres_empty_connection.execute("SELECT version FROM schema_migration").fetchall() == []
    )
