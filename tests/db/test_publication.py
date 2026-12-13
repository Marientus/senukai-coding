from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from bqscraper.coordinator import CategorySeed, Coordinator, RunSpec
from bqscraper.health.rules import run_gate
from bqscraper.publish import (
    PublicationConflictError,
    PublicationError,
    PublicationOrderError,
    PublicationResult,
    publish_run,
)
from bqscraper.report import export_published_run

pytestmark = pytest.mark.db

_CATEGORY_URL = "https://www.diy.com/category/widgets.cat"


@dataclass(frozen=True)
class _Product:
    retailer_product_id: str
    content_hash: str
    price: Decimal
    outcome: str = "ok"


def _retailer(connection: psycopg.Connection) -> UUID:
    retailer_id = uuid4()
    connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    connection.commit()
    return retailer_id


def _accepted_run(
    connection: psycopg.Connection,
    retailer_id: UUID,
    run_date: date,
    products: tuple[_Product, ...],
    *,
    offer_policy_version: int = 1,
    hash_schema_version: int = 1,
) -> UUID:
    spec = RunSpec(
        retailer_id=retailer_id,
        run_date=run_date,
        kind="manual",
        categories=(CategorySeed(_CATEGORY_URL, "Widgets"),),
        scope={"country": "UK"},
        robots_hash="c" * 64,
        offer_policy_version=offer_policy_version,
        hash_schema_version=hash_schema_version,
    )
    with Coordinator(connection, retailer_id) as coordinator:
        run = coordinator.create_or_resume(spec)
        category_id = connection.execute(
            "SELECT id FROM category WHERE retailer_id = %s AND url = %s",
            (retailer_id, _CATEGORY_URL),
        ).fetchone()[0]
        for item in products:
            row = connection.execute(
                """
                INSERT INTO product (retailer_id, retailer_product_id)
                VALUES (%s, %s)
                ON CONFLICT (retailer_id, retailer_product_id) DO UPDATE
                SET retailer_product_id = EXCLUDED.retailer_product_id
                RETURNING id
                """,
                (retailer_id, item.retailer_product_id),
            ).fetchone()
            assert row is not None
            product_id = row[0]
            connection.execute(
                """
                INSERT INTO run_product_membership (
                    retailer_id, run_date, run_id, category_id, product_id
                )
                VALUES (%s, %s, %s, %s, %s)
                """,
                (retailer_id, run_date, run.run_id, category_id, product_id),
            )
            connection.execute(
                """
                INSERT INTO run_product (
                    retailer_id, run_date, run_id, product_id, outcome, content_hash
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (retailer_id, run_date, run.run_id, product_id, item.outcome, item.content_hash),
            )
            if item.outcome == "ok":
                connection.execute(
                    """
                    INSERT INTO staged_observation (
                        retailer_id, run_date, run_id, product_id, name, brand, price,
                        currency, promo_state, category_path, seller_name, seller_type,
                        is_available, product_url, image_url, attributes, offers,
                        field_sources, content_hash
                    )
                    VALUES (
                        %s, %s, %s, %s, 'Widget', 'Brand', %s, 'GBP',
                        'no_promo', ARRAY['Widgets'], 'B&Q', 'first_party', true,
                        %s, 'https://media.diy.com/is/image/widget', %s, %s, %s, %s
                    )
                    """,
                    (
                        retailer_id,
                        run_date,
                        run.run_id,
                        product_id,
                        item.price,
                        f"https://www.diy.com/departments/widget/{item.retailer_product_id}_BQ.prd",
                        Jsonb({"colour": "blue"}),
                        Jsonb([]),
                        Jsonb({"name": "jsonld", "price": "jsonld"}),
                        item.content_hash,
                    ),
                )
        successful = sum(item.outcome == "ok" for item in products)
        connection.execute(
            "UPDATE crawl_task SET state = 'done' WHERE run_id = %s",
            (run.run_id,),
        )
        connection.execute(
            """
            UPDATE run_category_coverage
            SET advertised_total = %s, discovered = %s, fetched = %s, parsed = %s,
                valid = %s, persisted = %s, pages = 1, discovery_complete = true,
                stop_reason = 'advertised_total_reached'
            WHERE run_id = %s
            """,
            (
                len(products),
                len(products),
                len(products),
                successful,
                successful,
                successful,
                run.run_id,
            ),
        )
        connection.commit()
        coordinator.collect(run.run_id)
        execution_id = uuid4()
        connection.execute(
            """
            INSERT INTO check_execution (
                id, retailer_id, run_date, run_id, kind, status, required_checks
            )
            VALUES (%s, %s, %s, %s, 'gate', 'passed', %s)
            """,
            (execution_id, retailer_id, run_date, run.run_id, []),
        )
        connection.execute(
            """
            UPDATE scrape_run
            SET status = 'accepted', gate_check_execution_id = %s, decided_at = now()
            WHERE id = %s
            """,
            (execution_id, run.run_id),
        )
        connection.commit()
    return run.run_id


def _publish(
    connection: psycopg.Connection,
    retailer_id: UUID,
    run_date: date,
    products: tuple[_Product, ...],
    *,
    offer_policy_version: int = 1,
    hash_schema_version: int = 1,
) -> PublicationResult:
    run_id = _accepted_run(
        connection,
        retailer_id,
        run_date,
        products,
        offer_policy_version=offer_policy_version,
        hash_schema_version=hash_schema_version,
    )
    return publish_run(connection, run_id)


def test_quarantine_preserves_current_and_membership_then_resolves_on_recovery(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    connection = postgres_connection
    retailer_id = _retailer(connection)
    products = tuple(_Product(str(i), "a" * 64, Decimal("10")) for i in range(100))
    first = _publish(connection, retailer_id, date(2026, 12, 1), products)
    second_id = _accepted_run(
        connection,
        retailer_id,
        date(2026, 12, 2),
        tuple(_Product(str(i), "b" * 64, Decimal("12")) for i in range(101)),
    )
    with connection.transaction():
        connection.execute(
            "UPDATE scrape_run SET status = 'collected', gate_check_execution_id = NULL "
            "WHERE id = %s",
            (second_id,),
        )
        connection.execute(
            """
            UPDATE staged_observation SET image_url = 'https://example.com/image'
            WHERE run_id = %s AND product_id IN (
                SELECT id FROM product WHERE retailer_id = %s
                  AND retailer_product_id IN ('0', '100')
            )
            """,
            (second_id, retailer_id),
        )
    gate = run_gate(connection, second_id, quarantine_records=True)
    assert gate.status == "passed"
    quality = next(item for item in gate.results if item.name == "record_quality")
    assert quality.details["quarantined_products"] == 2
    assert quality.metric == Decimal("98.02")
    second = publish_run(connection, second_id)
    assert second.versions_created == 99
    paths = export_published_run(connection, second_id, tmp_path)
    exported = [json.loads(line) for line in paths.products.read_text().splitlines()]
    failed = next(item for item in exported if item["retailer_product_id"] == "0")
    assert failed["quarantined"] is True
    assert failed["product"] is None
    assert failed["quarantine_reasons"][0]["check"] == "type_format"
    with connection.transaction():
        assert connection.execute(
            """
            SELECT current.version_run_id, current.last_checked_run_id
            FROM product_current AS current JOIN product ON product.id = current.product_id
            WHERE product.retailer_id = %s AND product.retailer_product_id = '0'
            """,
            (retailer_id,),
        ).fetchone() == (first.run_id, first.run_id)
        assert (
            connection.execute(
                """
            SELECT count(*) FROM product_event WHERE run_id = %s AND product_id = (
                SELECT id FROM product WHERE retailer_id = %s AND retailer_product_id = '0'
            )
            """,
                (second_id, retailer_id),
            ).fetchone()[0]
            == 0
        )
        assert connection.execute(
            """
            SELECT version_run_id FROM run_product WHERE run_id = %s AND product_id = (
                SELECT id FROM product WHERE retailer_id = %s AND retailer_product_id = '0'
            )
            """,
            (second_id, retailer_id),
        ).fetchone() == (None,)
    recovered = (*products, _Product("100", "a" * 64, Decimal("10")))
    third_id = _accepted_run(connection, retailer_id, date(2026, 12, 3), recovered)
    with connection.transaction():
        connection.execute(
            "UPDATE scrape_run SET status = 'collected', gate_check_execution_id = NULL "
            "WHERE id = %s",
            (third_id,),
        )
    assert run_gate(connection, third_id, quarantine_records=True).status == "passed"
    third = publish_run(connection, third_id)
    with connection.transaction():
        assert connection.execute(
            "SELECT resolved_at IS NOT NULL, resolved_run_id FROM quarantined_product "
            "WHERE run_id = %s",
            (second_id,),
        ).fetchall() == [(True, third.run_id), (True, third.run_id)]
        assert connection.execute(
            """
            SELECT event FROM product_event WHERE run_id = %s AND product_id = (
                SELECT id FROM product WHERE retailer_id = %s AND retailer_product_id = '100'
            )
            """,
            (third.run_id, retailer_id),
        ).fetchone() == ("new",)
    assert publish_run(connection, second_id).newly_published is False


def test_confirmed_sold_out_observation_publishes_availability_change(
    postgres_connection: psycopg.Connection,
) -> None:
    connection = postgres_connection
    retailer_id = _retailer(connection)
    first = _publish(
        connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    second_id = _accepted_run(
        connection,
        retailer_id,
        date(2026, 12, 2),
        (_Product("12345", "b" * 64, Decimal("10.00")),),
    )
    with connection.transaction():
        connection.execute(
            "UPDATE scrape_run SET status = 'collected', gate_check_execution_id = NULL "
            "WHERE id = %s",
            (second_id,),
        )
        connection.execute(
            """
            UPDATE staged_observation
            SET price = NULL, currency = NULL, seller_name = NULL, seller_type = 'unknown',
                is_available = false,
                offers = %s
            WHERE run_id = %s
            """,
            (
                Jsonb([{"availability": "out_of_stock"}]),
                second_id,
            ),
        )
        connection.execute(
            """
            UPDATE run_product
            SET content_hash = %s
            WHERE run_id = %s
            """,
            ("b" * 64, second_id),
        )

    gate = run_gate(connection, second_id, quarantine_records=True)
    quality = next(item for item in gate.results if item.name == "record_quality")

    assert gate.status == "passed"
    assert quality.details["quarantined_products"] == 0
    publish_run(connection, second_id)

    with connection.transaction():
        current = connection.execute(
            """
            SELECT version.is_available, version.price, version.seller_type
            FROM product_current AS current
            JOIN product_version AS version
              ON version.run_date = current.version_run_date
             AND version.run_id = current.version_run_id
             AND version.product_id = current.product_id
            WHERE current.retailer_id = %s
            """,
            (retailer_id,),
        ).fetchone()
        event = connection.execute(
            """
            SELECT event, changed_fields
            FROM product_event
            WHERE run_id = %s AND event = 'changed'
            """,
            (second_id,),
        ).fetchone()

    assert current == (False, None, "unknown")
    assert event == ("changed", ["price", "availability", "seller/offers"])
    assert first.newly_published is True


def test_a_to_b_to_a_creates_three_versions_and_change_events(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    first = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    second = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 2),
        (_Product("12345", "b" * 64, Decimal("12.00")),),
    )
    third = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 3),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )

    product_id = postgres_connection.execute(
        "SELECT id FROM product WHERE retailer_id = %s AND retailer_product_id = '12345'",
        (retailer_id,),
    ).fetchone()[0]
    versions = postgres_connection.execute(
        """
        SELECT content_hash
        FROM product_version
        WHERE retailer_id = %s AND product_id = %s
        ORDER BY run_date
        """,
        (retailer_id, product_id),
    ).fetchall()
    events = postgres_connection.execute(
        """
        SELECT run_id, event, changed_fields
        FROM product_event
        WHERE retailer_id = %s AND product_id = %s
        ORDER BY run_date
        """,
        (retailer_id, product_id),
    ).fetchall()

    assert first.newly_published and second.newly_published and third.newly_published
    assert [row[0] for row in versions] == ["a" * 64, "b" * 64, "a" * 64]
    assert events == [
        (first.run_id, "new", []),
        (second.run_id, "changed", ["price"]),
        (third.run_id, "changed", ["price"]),
    ]
    assert postgres_connection.execute(
        "SELECT name, price FROM v_product_state WHERE product_id = %s",
        (product_id,),
    ).fetchone() == ("Widget", Decimal("10.00"))
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM v_product_history WHERE product_id = %s",
            (product_id,),
        ).fetchone()[0]
        == 3
    )
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM v_product_events WHERE product_id = %s",
            (product_id,),
        ).fetchone()[0]
        == 3
    )


def test_failed_observation_resolves_old_version_without_advancing_freshness(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    first = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    failed = _accepted_run(
        postgres_connection,
        retailer_id,
        date(2026, 12, 2),
        (_Product("12345", "a" * 64, Decimal("10.00"), outcome="refused"),),
    )
    publish_run(postgres_connection, failed)

    row = postgres_connection.execute(
        """
        SELECT ledger.version_run_id, current.last_checked_run_id,
               current.last_successful_check_at, scope.last_success_run_id
        FROM run_product AS ledger
        JOIN product ON product.id = ledger.product_id
        JOIN product_current AS current ON current.product_id = product.id
        JOIN scope_product AS scope ON scope.product_id = product.id
        WHERE ledger.run_id = %s AND scope.scope_hash = (
            SELECT scope_hash FROM scrape_run WHERE id = %s
        )
        """,
        (failed, failed),
    ).fetchone()

    assert row is not None
    assert row[0] == first.run_id
    assert row[1] == first.run_id
    assert row[2] is not None
    assert row[3] == first.run_id


def test_new_returned_and_not_observed_events_follow_scope_membership(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    first = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    missing = _publish(postgres_connection, retailer_id, date(2026, 12, 2), ())
    returned = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 3),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )

    product_id = postgres_connection.execute(
        "SELECT id FROM product WHERE retailer_id = %s AND retailer_product_id = '12345'",
        (retailer_id,),
    ).fetchone()[0]
    events = postgres_connection.execute(
        """
        SELECT run_id, event FROM product_event
        WHERE retailer_id = %s AND product_id = %s
        ORDER BY run_date, event
        """,
        (retailer_id, product_id),
    ).fetchall()

    assert events == [
        (first.run_id, "new"),
        (missing.run_id, "not_observed"),
        (returned.run_id, "returned"),
    ]


def test_policy_change_uses_rebaselined_event(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    second = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 2),
        (_Product("12345", "b" * 64, Decimal("12.00")),),
        offer_policy_version=2,
    )

    assert (
        postgres_connection.execute(
            "SELECT event FROM product_event WHERE run_id = %s "
            "AND event IN ('changed', 'rebaselined')",
            (second.run_id,),
        ).fetchone()[0]
        == "rebaselined"
    )


def test_incomplete_discovery_suppresses_not_observed(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    run_id = _accepted_run(postgres_connection, retailer_id, date(2026, 12, 2), ())
    postgres_connection.execute(
        "UPDATE run_category_coverage SET discovery_complete = false WHERE run_id = %s",
        (run_id,),
    )
    postgres_connection.commit()

    publish_run(postgres_connection, run_id)

    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM product_event WHERE run_id = %s AND event = 'not_observed'",
            (run_id,),
        ).fetchone()[0]
        == 0
    )


def test_publication_is_ordered_and_adopts_frozen_accepted_generation(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    earlier = _accepted_run(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    later = _accepted_run(
        postgres_connection,
        retailer_id,
        date(2026, 12, 2),
        (_Product("12345", "b" * 64, Decimal("12.00")),),
    )

    with pytest.raises(PublicationOrderError):
        publish_run(postgres_connection, later)

    publish_run(postgres_connection, earlier)
    publish_run(postgres_connection, later)

    assert postgres_connection.execute(
        "SELECT status, coordinator_generation FROM scrape_run WHERE id = %s",
        (earlier,),
    ).fetchone() == (
        "published",
        postgres_connection.execute(
            "SELECT coordinator_generation FROM retailer WHERE id = %s",
            (retailer_id,),
        ).fetchone()[0],
    )


def test_published_run_replay_is_a_no_op(postgres_connection: psycopg.Connection) -> None:
    retailer_id = _retailer(postgres_connection)
    first = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    replay = publish_run(postgres_connection, first.run_id)

    assert first.newly_published is True
    assert replay.newly_published is False
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM product_version WHERE run_id = %s",
            (first.run_id,),
        ).fetchone()[0]
        == 1
    )


def test_publication_failure_rolls_back_the_entire_run(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    run_id = _accepted_run(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    postgres_connection.execute(
        """
        CREATE FUNCTION reject_test_publication() RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION 'injected publication failure';
        END;
        $$ LANGUAGE plpgsql
        """
    )
    postgres_connection.execute(
        """
        CREATE TRIGGER reject_test_publication
        BEFORE INSERT ON product_event
        FOR EACH ROW EXECUTE FUNCTION reject_test_publication()
        """
    )
    postgres_connection.commit()

    with pytest.raises(psycopg.errors.RaiseException, match="injected publication failure"):
        publish_run(postgres_connection, run_id)

    assert (
        postgres_connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s",
            (run_id,),
        ).fetchone()[0]
        == "accepted"
    )
    assert (
        postgres_connection.execute(
            "SELECT published_run_id FROM retailer WHERE id = %s",
            (retailer_id,),
        ).fetchone()[0]
        is None
    )
    assert postgres_connection.execute("SELECT count(*) FROM product_version").fetchone()[0] == 0
    assert postgres_connection.execute("SELECT count(*) FROM product_current").fetchone()[0] == 0
    assert postgres_connection.execute("SELECT count(*) FROM scope_product").fetchone()[0] == 0


def test_publication_requires_a_passing_gate_execution(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    run_id = _accepted_run(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    postgres_connection.execute(
        """
        UPDATE check_execution
        SET status = 'failed'
        WHERE id = (SELECT gate_check_execution_id FROM scrape_run WHERE id = %s)
        """,
        (run_id,),
    )
    postgres_connection.commit()

    with pytest.raises(PublicationError, match="passing gate"):
        publish_run(postgres_connection, run_id)


def test_accepted_run_with_partial_publication_artifacts_fails_closed(
    postgres_connection: psycopg.Connection,
) -> None:
    retailer_id = _retailer(postgres_connection)
    run_id = _accepted_run(
        postgres_connection,
        retailer_id,
        date(2026, 12, 1),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )
    product_id = postgres_connection.execute(
        "SELECT id FROM product WHERE retailer_id = %s AND retailer_product_id = '12345'",
        (retailer_id,),
    ).fetchone()[0]
    run_date = postgres_connection.execute(
        "SELECT run_date FROM scrape_run WHERE id = %s",
        (run_id,),
    ).fetchone()[0]
    postgres_connection.execute(
        """
        INSERT INTO product_event (retailer_id, run_date, run_id, product_id, event)
        VALUES (%s, %s, %s, %s, 'new')
        """,
        (retailer_id, run_date, run_id, product_id),
    )
    postgres_connection.commit()

    with pytest.raises(PublicationConflictError, match="publication artifacts"):
        publish_run(postgres_connection, run_id)


def test_published_run_export_separates_gate_and_marks_llm_not_audited(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id = _retailer(postgres_connection)
    published = _publish(
        postgres_connection,
        retailer_id,
        date(2026, 12, 12),
        (_Product("12345", "a" * 64, Decimal("10.00")),),
    )

    exported = export_published_run(postgres_connection, published.run_id, tmp_path)

    assert exported.directory == tmp_path / str(published.run_id)
    health = json.loads(exported.health.read_text(encoding="utf-8"))
    products = [
        json.loads(line) for line in exported.products.read_text(encoding="utf-8").splitlines()
    ]
    report = exported.report.read_text(encoding="utf-8")

    assert health["run"]["status"] == "published"
    assert health["gate"]["status"] == "passed"
    assert health["llm"]["status"] == "not_audited"
    assert health["llm"]["display_status"] == "NOT AUDITED"
    assert health["crawl"]["discovery_complete"] is True
    assert len(products) == 1
    assert products[0]["retailer_product_id"] == "12345"
    assert products[0]["product"]["price"] == "10.00"
    assert "NOT AUDITED" in report
    assert "Rule gate: **passed**" in report
