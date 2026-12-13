"""PostgreSQL connection and schema setup."""

from __future__ import annotations

import os
from importlib.resources import files
from typing import Any

import psycopg
from psycopg import Connection


def connect(url: str | None = None) -> Connection[Any]:
    dsn = url or os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("set DATABASE_URL or pass --database-url")
    return psycopg.connect(dsn)


def migrate(connection: Connection[Any]) -> None:
    """Apply the schema. Every statement is idempotent, so this is safe to rerun."""
    schema = files("bqscraper").joinpath("schema.sql").read_text(encoding="utf-8")
    with connection.transaction():
        connection.execute(schema)
