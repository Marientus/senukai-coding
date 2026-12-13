"""Atomic publication of accepted scrape runs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb


class PublicationError(RuntimeError):
    """A run cannot be published without violating a publication invariant."""


class PublicationOrderError(PublicationError):
    """An earlier accepted run must be published first."""


class PublicationConflictError(PublicationError):
    """Frozen run data conflicts with the expected publication state."""


@dataclass(frozen=True)
class PublicationResult:
    run_id: UUID
    newly_published: bool
    versions_created: int = 0
    events_created: int = 0


@dataclass(frozen=True)
class _CurrentProduct:
    version_run_date: date
    version_run_id: UUID
    content_hash: str
    offer_policy_version: int
    hash_schema_version: int
    values: Mapping[str, Any]


_VERSION_FIELDS = (
    "name",
    "description",
    "brand",
    "ean",
    "price",
    "currency",
    "was_price",
    "promo_state",
    "promo_label",
    "category_path",
    "seller_name",
    "seller_type",
    "offers",
    "is_available",
    "product_url",
    "image_url",
    "attributes",
    "field_sources",
    "content_hash",
)
_JSON_FIELDS = frozenset({"offers", "attributes", "field_sources"})
_VERSION_SELECT = ", ".join(f"version.{field}" for field in _VERSION_FIELDS)
_OBSERVATION_SELECT = ", ".join(f"observation.{field}" for field in _VERSION_FIELDS)


def publish_run(connection: Connection[Any], run_id: UUID) -> PublicationResult:
    """Publish one accepted run atomically; a replay of a published run is a no-op."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise PublicationError("publication requires an idle connection")

    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        retailer = connection.execute(
            """
            SELECT id, coordinator_generation, published_run_id
            FROM retailer
            WHERE id = (SELECT retailer_id FROM scrape_run WHERE id = %s)
            FOR UPDATE
            """,
            (run_id,),
        ).fetchone()
        if retailer is None:
            raise PublicationError(f"run {run_id} does not exist")
        retailer_id = retailer[0]
        generation = int(retailer[1])

        run = connection.execute(
            """
            SELECT retailer_id, run_date, status, coordinator_generation,
                   scope_hash, offer_policy_version, hash_schema_version,
                   gate_check_execution_id, started_at
            FROM scrape_run
            WHERE id = %s
            FOR UPDATE
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            raise PublicationError(f"run {run_id} does not exist")
        if run[0] != retailer_id:
            raise PublicationError(f"run {run_id} belongs to a different retailer")
        if run[2] == "published":
            result = PublicationResult(run_id=run_id, newly_published=False)
        else:
            if run[2] != "accepted":
                raise PublicationError(f"run {run_id} is not accepted")
            _validate_gate_execution(connection, run_id, run[7])
            if retailer[2] == run_id or _has_publication_artifacts(connection, run_id):
                raise PublicationConflictError(
                    f"accepted run {run_id} already has publication artifacts"
                )
            if int(run[3]) != generation:
                _adopt_accepted_generation(connection, run_id, generation)
            _require_publication_order(connection, retailer_id, run_id, run[8])
            versions, events = _publish_data(
                connection,
                retailer_id=retailer_id,
                run_id=run_id,
                run_date=run[1],
                scope_hash=run[4],
                offer_policy_version=int(run[5]),
                hash_schema_version=int(run[6]),
            )
            connection.execute(
                """
                UPDATE retailer
                SET published_run_id = %s
                WHERE id = %s
                """,
                (run_id, retailer_id),
            )
            updated = connection.execute(
                """
                UPDATE scrape_run
                SET status = 'published', published_at = clock_timestamp()
                WHERE id = %s
                  AND retailer_id = %s
                  AND status = 'accepted'
                  AND coordinator_generation = %s
                """,
                (run_id, retailer_id, generation),
            )
            if updated.rowcount != 1:
                raise PublicationConflictError(f"run {run_id} changed during publication")
            result = PublicationResult(
                run_id=run_id,
                newly_published=True,
                versions_created=versions,
                events_created=events,
            )

    return result


def _validate_gate_execution(
    connection: Connection[Any],
    run_id: UUID,
    execution_id: UUID | None,
) -> None:
    if execution_id is None:
        raise PublicationError(f"run {run_id} has no gate execution")
    execution = connection.execute(
        """
        SELECT kind, status
        FROM check_execution
        WHERE id = %s AND run_id = %s
        """,
        (execution_id, run_id),
    ).fetchone()
    if execution is None or execution != ("gate", "passed"):
        raise PublicationError(f"run {run_id} has no passing gate execution")


def _adopt_accepted_generation(
    connection: Connection[Any],
    run_id: UUID,
    generation: int,
) -> None:
    """Allow recovery to publish frozen accepted work under the current coordinator fence."""
    updated = connection.execute(
        """
        UPDATE scrape_run
        SET coordinator_generation = %s
        WHERE id = %s AND status = 'accepted'
        """,
        (generation, run_id),
    )
    if updated.rowcount != 1:
        raise PublicationConflictError(f"could not adopt accepted run {run_id}")


def _require_publication_order(
    connection: Connection[Any],
    retailer_id: UUID,
    run_id: UUID,
    started_at: datetime,
) -> None:
    earlier = connection.execute(
        """
        SELECT id
        FROM scrape_run
        WHERE retailer_id = %s
          AND status = 'accepted'
          AND id <> %s
          AND (started_at, id) < (%s, %s)
        ORDER BY started_at, id
        LIMIT 1
        """,
        (retailer_id, run_id, started_at, run_id),
    ).fetchone()
    if earlier is not None:
        raise PublicationOrderError(
            f"run {earlier[0]} must be published before accepted run {run_id}"
        )


def _has_publication_artifacts(connection: Connection[Any], run_id: UUID) -> bool:
    row = connection.execute(
        """
        SELECT EXISTS (
            SELECT 1 FROM product_version WHERE run_id = %s
            UNION ALL
            SELECT 1 FROM product_event WHERE run_id = %s
            UNION ALL
            SELECT 1 FROM product_current WHERE published_run_id = %s
            UNION ALL
            SELECT 1 FROM scope_product WHERE last_member_run_id = %s
            UNION ALL
            SELECT 1 FROM run_product WHERE run_id = %s AND version_run_id IS NOT NULL
        )
        """,
        (run_id, run_id, run_id, run_id, run_id),
    ).fetchone()
    return row is not None and bool(row[0])


def _publish_data(
    connection: Connection[Any],
    *,
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
    scope_hash: str,
    offer_policy_version: int,
    hash_schema_version: int,
) -> tuple[int, int]:
    memberships = _load_memberships(connection, retailer_id, run_id, run_date)
    outcomes = _load_outcomes(connection, retailer_id, run_id, run_date)
    observations = _load_observations(connection, retailer_id, run_id, run_date)
    _validate_run_rows(memberships, outcomes, observations)
    quarantined = {
        row[0]
        for row in connection.execute(
            "SELECT product_id FROM quarantined_product WHERE run_id = %s",
            (run_id,),
        ).fetchall()
    }
    product_ids = sorted(memberships | set(outcomes))
    current = _load_current_products(connection, retailer_id, product_ids)
    prior_scope_run = _load_prior_scope_run(connection, retailer_id, scope_hash, run_id)
    prior_memberships = (
        _load_memberships(connection, retailer_id, prior_scope_run[0], prior_scope_run[1])
        if prior_scope_run is not None
        else set()
    )
    scope_rows = _load_scope_products(connection, retailer_id, scope_hash, memberships)
    complete_discovery = _all_categories_complete(connection, retailer_id, run_id, run_date)

    version_rows: list[tuple[Any, ...]] = []
    current_rows: list[tuple[Any, ...]] = []
    product_events: list[tuple[Any, ...]] = []

    for product_id in sorted(outcomes):
        if outcomes[product_id] != "ok" or product_id in quarantined:
            continue
        observation = observations[product_id]
        previous = current.get(product_id)
        if previous is None or previous.content_hash != observation["content_hash"]:
            version_rows.append(
                (
                    retailer_id,
                    run_date,
                    run_id,
                    product_id,
                    *_db_version_values(observation),
                )
            )
            if previous is not None:
                event = (
                    "rebaselined"
                    if previous.offer_policy_version != offer_policy_version
                    or previous.hash_schema_version != hash_schema_version
                    else "changed"
                )
                product_events.append(
                    (
                        retailer_id,
                        run_date,
                        run_id,
                        product_id,
                        event,
                        _changed_fields(previous.values, observation),
                    )
                )
            version_date, version_id = run_date, run_id
        else:
            version_date = previous.version_run_date
            version_id = previous.version_run_id
        current_rows.append(
            (
                retailer_id,
                run_date,
                run_id,
                product_id,
                version_date,
                version_id,
                observation["content_hash"],
            )
        )

    scope_upserts: list[tuple[Any, ...]] = []
    for product_id in sorted(memberships):
        if product_id in quarantined:
            continue
        is_success = outcomes[product_id] == "ok"
        if product_id not in scope_rows:
            scope_event: str | None = "new"
        elif prior_scope_run is not None and product_id not in prior_memberships:
            scope_event = "returned"
        else:
            scope_event = None
        if scope_event is not None:
            product_events.append((retailer_id, run_date, run_id, product_id, scope_event, []))
        scope_upserts.append(
            (
                retailer_id,
                scope_hash,
                product_id,
                run_id,
                run_id,
                run_id if is_success else None,
            )
        )

    if complete_discovery and prior_scope_run is not None:
        for product_id in sorted(prior_memberships - memberships):
            product_events.append((retailer_id, run_date, run_id, product_id, "not_observed", []))

    if version_rows:
        _execute_many(
            connection,
            f"""
            INSERT INTO product_version (
                retailer_id, run_date, run_id, product_id, {", ".join(_VERSION_FIELDS)}
            )
            VALUES ({", ".join(["%s"] * (4 + len(_VERSION_FIELDS)))})
            """,
            version_rows,
        )
    if current_rows:
        _execute_many(
            connection,
            """
            INSERT INTO product_current (
                retailer_id, product_id, version_run_date, version_run_id,
                content_hash, published_run_id, last_changed_at,
                last_successful_check_at, last_checked_run_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp(), clock_timestamp(), %s)
            ON CONFLICT (product_id) DO UPDATE
            SET version_run_date = EXCLUDED.version_run_date,
                version_run_id = EXCLUDED.version_run_id,
                content_hash = EXCLUDED.content_hash,
                published_run_id = EXCLUDED.published_run_id,
                last_changed_at = CASE
                    WHEN product_current.content_hash IS DISTINCT FROM EXCLUDED.content_hash
                    THEN clock_timestamp()
                    ELSE product_current.last_changed_at
                END,
                last_successful_check_at = clock_timestamp(),
                last_checked_run_id = EXCLUDED.last_checked_run_id
            """,
            [
                (
                    row[0],
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    row[2],
                    row[2],
                )
                for row in current_rows
            ],
        )
    if scope_upserts:
        _execute_many(
            connection,
            """
            INSERT INTO scope_product (
                retailer_id, scope_hash, product_id, first_member_run_id,
                last_member_run_id, last_success_run_id
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (retailer_id, scope_hash, product_id) DO UPDATE
            SET last_member_run_id = EXCLUDED.last_member_run_id,
                last_success_run_id = COALESCE(
                    EXCLUDED.last_success_run_id, scope_product.last_success_run_id
                )
            """,
            scope_upserts,
        )
    if product_events:
        _execute_many(
            connection,
            """
            INSERT INTO product_event (
                retailer_id, run_date, run_id, product_id, event, changed_fields
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            product_events,
        )
    connection.execute(
        """
        UPDATE run_product AS ledger
        SET version_run_date = current.version_run_date,
            version_run_id = current.version_run_id
        FROM product_current AS current
        WHERE ledger.retailer_id = %s
          AND ledger.run_date = %s
          AND ledger.run_id = %s
          AND current.product_id = ledger.product_id
          AND NOT EXISTS (
              SELECT 1 FROM quarantined_product AS quarantine
              WHERE quarantine.run_id = ledger.run_id
                AND quarantine.product_id = ledger.product_id
          )
        """,
        (retailer_id, run_date, run_id),
    )
    connection.execute(
        """
        UPDATE quarantined_product AS quarantine
        SET resolved_at = clock_timestamp(), resolved_run_id = %s
        FROM scrape_run AS source, scrape_run AS target
        WHERE quarantine.run_id = source.id
          AND target.id = %s
          AND source.retailer_id = target.retailer_id
          AND source.scope_hash = target.scope_hash
          AND (source.started_at, source.id) < (target.started_at, target.id)
          AND quarantine.resolved_at IS NULL
          AND quarantine.product_id = ANY(%s::uuid[])
        """,
        (
            run_id,
            run_id,
            [p for p in outcomes if outcomes[p] == "ok" and p not in quarantined],
        ),
    )

    return len(version_rows), len(product_events)


def _load_memberships(
    connection: Connection[Any],
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
) -> set[UUID]:
    return {
        row[0]
        for row in connection.execute(
            """
            SELECT DISTINCT product_id
            FROM run_product_membership
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
            """,
            (retailer_id, run_date, run_id),
        ).fetchall()
    }


def _load_outcomes(
    connection: Connection[Any],
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
) -> dict[UUID, str]:
    return {
        row[0]: row[1]
        for row in connection.execute(
            """
            SELECT product_id, outcome
            FROM run_product
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
            ORDER BY product_id
            """,
            (retailer_id, run_date, run_id),
        ).fetchall()
    }


def _load_observations(
    connection: Connection[Any],
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
) -> dict[UUID, dict[str, Any]]:
    rows = connection.execute(
        f"""
        SELECT observation.product_id, {_OBSERVATION_SELECT}
        FROM staged_observation AS observation
        WHERE observation.retailer_id = %s
          AND observation.run_date = %s
          AND observation.run_id = %s
        ORDER BY observation.product_id
        """,
        (retailer_id, run_date, run_id),
    ).fetchall()
    return {row[0]: dict(zip(_VERSION_FIELDS, row[1:], strict=True)) for row in rows}


def _validate_run_rows(
    memberships: set[UUID],
    outcomes: Mapping[UUID, str],
    observations: Mapping[UUID, Mapping[str, Any]],
) -> None:
    if memberships != outcomes.keys():
        raise PublicationConflictError(
            "run membership and product outcome ledger contain different product IDs"
        )
    if any(
        (outcome == "ok") != (product_id in observations)
        for product_id, outcome in outcomes.items()
    ):
        raise PublicationConflictError(
            "successful outcomes must have one staged observation; failures must not"
        )


def _load_current_products(
    connection: Connection[Any],
    retailer_id: UUID,
    product_ids: Sequence[UUID],
) -> dict[UUID, _CurrentProduct]:
    if not product_ids:
        return {}
    rows = connection.execute(
        f"""
        SELECT current.product_id, current.version_run_date, current.version_run_id,
               current.content_hash,
               previous.offer_policy_version, previous.hash_schema_version,
               {_VERSION_SELECT}
        FROM product_current AS current
        JOIN product_version AS version
          ON version.run_date = current.version_run_date
         AND version.run_id = current.version_run_id
         AND version.product_id = current.product_id
        JOIN scrape_run AS previous ON previous.id = current.published_run_id
        WHERE current.retailer_id = %s
          AND current.product_id = ANY(%s::uuid[])
        ORDER BY current.product_id
        FOR UPDATE OF current
        """,
        (retailer_id, list(product_ids)),
    ).fetchall()
    return {
        row[0]: _CurrentProduct(
            version_run_date=row[1],
            version_run_id=row[2],
            content_hash=row[3],
            offer_policy_version=int(row[4]),
            hash_schema_version=int(row[5]),
            values=dict(zip(_VERSION_FIELDS, row[6:], strict=True)),
        )
        for row in rows
    }


def _load_prior_scope_run(
    connection: Connection[Any],
    retailer_id: UUID,
    scope_hash: str,
    run_id: UUID,
) -> tuple[UUID, date] | None:
    row = connection.execute(
        """
        SELECT id, run_date
        FROM scrape_run
        WHERE retailer_id = %s
          AND scope_hash = %s
          AND status = 'published'
          AND id <> %s
        ORDER BY published_at DESC, id DESC
        LIMIT 1
        """,
        (retailer_id, scope_hash, run_id),
    ).fetchone()
    return (row[0], row[1]) if row is not None else None


def _load_scope_products(
    connection: Connection[Any],
    retailer_id: UUID,
    scope_hash: str,
    product_ids: set[UUID],
) -> set[UUID]:
    if not product_ids:
        return set()
    return {
        row[0]
        for row in connection.execute(
            """
            SELECT product_id
            FROM scope_product
            WHERE retailer_id = %s
              AND scope_hash = %s
              AND product_id = ANY(%s::uuid[])
            """,
            (retailer_id, scope_hash, list(product_ids)),
        ).fetchall()
    }


def _execute_many(
    connection: Connection[Any],
    query: str,
    rows: Sequence[Sequence[Any]],
) -> None:
    with connection.cursor() as cursor:
        cursor.executemany(query, rows)


def _all_categories_complete(
    connection: Connection[Any],
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
) -> bool:
    row = connection.execute(
        """
        SELECT count(*), bool_and(discovery_complete)
        FROM run_category_coverage
        WHERE retailer_id = %s AND run_date = %s AND run_id = %s
        """,
        (retailer_id, run_date, run_id),
    ).fetchone()
    return row is not None and int(row[0]) > 0 and bool(row[1])


def _db_version_values(values: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(
        Jsonb(values[field]) if field in _JSON_FIELDS else values[field]
        for field in _VERSION_FIELDS
    )


def _changed_fields(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
) -> list[str]:
    changed: list[str] = []
    if any(previous[field] != current[field] for field in ("price", "currency")):
        changed.append("price")
    if any(
        previous[field] != current[field] for field in ("was_price", "promo_state", "promo_label")
    ):
        changed.append("promotion")
    if previous["is_available"] != current["is_available"]:
        changed.append("availability")
    if any(previous[field] != current[field] for field in ("seller_name", "seller_type", "offers")):
        changed.append("seller/offers")
    if any(
        previous[field] != current[field]
        for field in (
            "name",
            "description",
            "brand",
            "ean",
            "category_path",
            "image_url",
            "attributes",
        )
    ):
        changed.append("other")
    return changed
