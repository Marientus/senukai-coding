"""Bounded retention for run-scoped rows and archived response bodies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from psycopg import Connection
from psycopg.pq import TransactionStatus

from bqscraper.archive import GarbageCollectionResult, garbage_collect

_TERMINAL_RUN_STATUSES = ("rejected", "published", "aborted")
_RETENTION_TABLES = (
    ("crawl_task", 30, "days"),
    ("staged_observation", 30, "days"),
    ("run_product", 13, "months"),
    ("run_product_membership", 13, "months"),
    ("run_category_coverage", 13, "months"),
)


class RetentionError(RuntimeError):
    """Retention cannot safely operate on the supplied connection or policy."""


@dataclass(frozen=True)
class RetentionResult:
    deleted_rows: tuple[tuple[str, int], ...]
    archive: GarbageCollectionResult


def prune_retained_data(
    connection: Connection[Any],
    archive_root: Path,
    *,
    now: datetime | None = None,
    batch_size: int = 1_000,
    max_batches: int = 10,
    archive_minimum_age: timedelta = timedelta(days=14),
) -> RetentionResult:
    """Delete expired run evidence in bounded batches and collect unreferenced raw objects."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RetentionError("retention requires an idle connection")
    if batch_size <= 0 or max_batches <= 0:
        raise ValueError("batch_size and max_batches must be positive")
    if archive_minimum_age < timedelta(0):
        raise ValueError("archive_minimum_age cannot be negative")
    current_time = now or datetime.now(UTC)
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    current_date = current_time.astimezone(UTC).date()
    deleted: list[tuple[str, int]] = []

    for table, retention_value, retention_unit in _RETENTION_TABLES:
        cutoff = (
            current_date - timedelta(days=retention_value)
            if retention_unit == "days"
            else _subtract_months(current_date, retention_value)
        )
        total = 0
        for _ in range(max_batches):
            with connection.transaction():
                rows = connection.execute(
                    f"""
                    WITH expired AS (
                        SELECT target.ctid
                        FROM {table} AS target
                        JOIN scrape_run AS run ON run.id = target.run_id
                        WHERE run.status = ANY(%s)
                          AND run.run_date < %s
                        ORDER BY run.run_date, target.ctid
                        LIMIT %s
                        FOR UPDATE OF target SKIP LOCKED
                    )
                    DELETE FROM {table} AS target
                    USING expired
                    WHERE target.ctid = expired.ctid
                    RETURNING 1
                    """,
                    (list(_TERMINAL_RUN_STATUSES), cutoff, batch_size),
                ).fetchall()
            total += len(rows)
            if len(rows) < batch_size:
                break
        deleted.append((table, total))

    with connection.transaction():
        references = connection.execute(
            """
            SELECT raw_object_ref
            FROM staged_observation
            WHERE raw_object_ref IS NOT NULL
            UNION
            SELECT raw_object_ref
            FROM run_product
            WHERE raw_object_ref IS NOT NULL
            UNION
            SELECT evidence->>'last_listing_object_ref'
            FROM run_category_coverage
            WHERE evidence ? 'last_listing_object_ref'
            """
        ).fetchall()
    archive_result = garbage_collect(
        archive_root,
        referenced_objects=(row[0] for row in references if row[0] is not None),
        minimum_age=archive_minimum_age,
    )
    return RetentionResult(tuple(deleted), archive_result)


def _subtract_months(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 - months
    year, month_zero = divmod(month_index, 12)
    month = month_zero + 1
    last_day = (
        date(year + 1, 1, 1) - timedelta(days=1)
        if month == 12
        else date(year, month + 1, 1) - timedelta(days=1)
    ).day
    return date(year, month, min(value.day, last_day))
