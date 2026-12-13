import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from bqscraper.db.migrations import apply_migrations


@pytest.fixture(scope="session")
def postgres_template() -> Iterator[tuple[str, str]]:
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")

    admin_dsn = make_conninfo(dsn, dbname="postgres")
    template_name = f"bq_template_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(template_name))
        )
    try:
        with psycopg.connect(make_conninfo(dsn, dbname=template_name)) as template:
            apply_migrations(template)
        yield admin_dsn, template_name
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(template_name)))


@pytest.fixture
def postgres_connection(postgres_template: tuple[str, str]) -> Iterator[psycopg.Connection]:
    admin_dsn, template_name = postgres_template
    database_name = f"bq_test_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(database_name),
                sql.Identifier(template_name),
            )
        )
    connection = psycopg.connect(make_conninfo(admin_dsn, dbname=database_name))
    try:
        yield connection
    finally:
        connection.close()
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))


@pytest.fixture
def postgres_empty_connection(
    postgres_template: tuple[str, str],
    tmp_path,
) -> Iterator[psycopg.Connection]:
    admin_dsn, _ = postgres_template
    database_name = f"bq_migration_test_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(database_name))
        )
    connection = psycopg.connect(make_conninfo(admin_dsn, dbname=database_name))
    try:
        empty_migrations = tmp_path / "empty_migrations"
        empty_migrations.mkdir()
        apply_migrations(connection, empty_migrations)
        yield connection
    finally:
        connection.close()
        with psycopg.connect(admin_dsn, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(database_name)))
