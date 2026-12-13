"""Publish a run that passed the gate, recording what changed since the previous run."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

from bqscraper.health.rules import OBSERVATIONS_SQL, find_baseline, run_gate

CHANGE_FIELDS = (
    "price",
    "currency",
    "was_price",
    "promo_state",
    "promo_label",
    "is_available",
    "seller_name",
    "seller_type",
)


def changed_fields(current: Mapping[str, Any], previous: Mapping[str, Any]) -> list[str]:
    return [name for name in CHANGE_FIELDS if current[name] != previous[name]]


def publish(
    connection: Connection[Any], run_id: UUID, accept: Collection[str] = ()
) -> dict[str, int]:
    """Re-run the gate, then publish the run and its change events in one transaction.

    `accept` names blocking checks a person has reviewed and accepted, e.g. fill_drift after a
    parser fix legitimately changes a field. The acceptance is recorded on the check row.
    """
    checks = run_gate(connection, run_id)
    failed = {c.name for c in checks if c.blocking and c.status == "failed"}
    if failed - set(accept):
        raise ValueError(f"run {run_id} failed blocking checks: {sorted(failed - set(accept))}")
    baseline_id = find_baseline(connection, run_id)
    with connection.transaction(), connection.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            UPDATE health_check SET details = details || '{"accepted": true}'
            WHERE run_id = %s AND layer = 'rule' AND name = ANY(%s)
            """,
            (run_id, sorted(failed)),
        )
        current = {
            row["product_id"]: row
            for row in cursor.execute(OBSERVATIONS_SQL, (run_id,))
            if row["outcome"] == "ok"
        }
        previous = (
            {
                row["product_id"]: row
                for row in cursor.execute(OBSERVATIONS_SQL, (baseline_id,))
                if row["outcome"] == "ok"
            }
            if baseline_id
            else {}
        )
        ever_published = {
            row["product_id"]
            for row in cursor.execute(
                """
                SELECT DISTINCT o.product_id FROM observation AS o
                JOIN scrape_run AS r ON r.id = o.run_id
                WHERE r.status = 'published' AND o.outcome = 'ok'
                """
            )
        }
        changes: list[tuple[int, str, list[str]]] = []
        for product_id, row in current.items():
            if product_id in previous:
                fields = changed_fields(row, previous[product_id])
                if fields:
                    changes.append((product_id, "changed", fields))
            elif product_id in ever_published:
                changes.append((product_id, "returned", []))
            else:
                changes.append((product_id, "new", []))
        # Only a product missing from this run's discovery is gone; a failed fetch is not news.
        discovered = {
            row[0]
            for row in connection.execute(
                "SELECT product_id FROM observation WHERE run_id = %s", (run_id,)
            )
        }
        changes.extend((pid, "gone", []) for pid in previous.keys() - discovered)

        cursor.executemany(
            """
            INSERT INTO product_change (run_id, product_id, change, changed_fields)
            VALUES (%s, %s, %s, %s)
            """,
            [(run_id, pid, change, fields) for pid, change, fields in changes],
        )
        cursor.execute(
            """
            UPDATE scrape_run
            SET status = 'published', published_at = now(), baseline_run_id = %s
            WHERE id = %s
            """,
            (baseline_id, run_id),
        )
    summary = {"new": 0, "changed": 0, "gone": 0, "returned": 0}
    for _, change, _ in changes:
        summary[change] += 1
    return summary
