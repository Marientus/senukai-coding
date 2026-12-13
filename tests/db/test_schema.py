from uuid import uuid4

import psycopg
import pytest

pytestmark = pytest.mark.db


def _insert_identity(connection: psycopg.Connection) -> tuple[object, object, object, object]:
    retailer_id = uuid4()
    run_id = uuid4()
    product_id = uuid4()
    run_date = "2026-12-12"
    connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, %s, %s, %s)",
        (retailer_id, "bq", "B&Q UK", "https://www.diy.com"),
    )
    connection.execute(
        """
        INSERT INTO scrape_run
            (id, retailer_id, run_date, kind, coordinator_generation, config_hash, scope_hash)
        VALUES (%s, %s, %s, 'manual', 0, %s, %s)
        """,
        (run_id, retailer_id, run_date, "a" * 64, "b" * 64),
    )
    connection.execute(
        "INSERT INTO product (id, retailer_id, retailer_product_id) VALUES (%s, %s, %s)",
        (product_id, retailer_id, "12345"),
    )
    return retailer_id, run_id, product_id, run_date


def test_run_bound_foreign_key_rejects_mismatched_run_date(postgres_connection) -> None:
    retailer_id, run_id, product_id, _ = _insert_identity(postgres_connection)

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        postgres_connection.execute(
            """
            INSERT INTO run_product (retailer_id, run_date, run_id, product_id, outcome)
            VALUES (%s, '2026-12-13', %s, %s, 'ok')
            """,
            (retailer_id, run_id, product_id),
        )


def test_product_version_rejects_negative_money(postgres_connection) -> None:
    retailer_id, run_id, product_id, run_date = _insert_identity(postgres_connection)

    with pytest.raises(psycopg.errors.CheckViolation):
        postgres_connection.execute(
            """
            INSERT INTO product_version
                (
                    retailer_id, run_date, run_id, product_id,
                    content_hash, price, currency, product_url
                )
            VALUES (%s, %s, %s, %s, %s, -0.01, 'GBP', %s)
            """,
            (
                retailer_id,
                run_date,
                run_id,
                product_id,
                "c" * 64,
                "https://www.diy.com/departments/widget/12345_BQ.prd",
            ),
        )


def test_product_version_enforces_promotion_enum(postgres_connection) -> None:
    retailer_id, run_id, product_id, run_date = _insert_identity(postgres_connection)

    with pytest.raises(psycopg.errors.CheckViolation):
        postgres_connection.execute(
            """
            INSERT INTO product_version
                (retailer_id, run_date, run_id, product_id, content_hash, promo_state, product_url)
            VALUES (%s, %s, %s, %s, %s, 'ended', %s)
            """,
            (
                retailer_id,
                run_date,
                run_id,
                product_id,
                "c" * 64,
                "https://www.diy.com/departments/widget/12345_BQ.prd",
            ),
        )


def test_permanent_product_cannot_be_deleted_while_version_exists(postgres_connection) -> None:
    retailer_id, run_id, product_id, run_date = _insert_identity(postgres_connection)
    postgres_connection.execute(
        """
        INSERT INTO product_version
            (retailer_id, run_date, run_id, product_id, content_hash, product_url)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            retailer_id,
            run_date,
            run_id,
            product_id,
            "c" * 64,
            "https://www.diy.com/departments/widget/12345_BQ.prd",
        ),
    )

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        postgres_connection.execute("DELETE FROM product WHERE id = %s", (product_id,))


def test_check_execution_supports_gate_and_diagnostic(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _insert_identity(postgres_connection)
    gate_id = uuid4()
    diagnostic_id = uuid4()

    for execution_id, kind in ((gate_id, "gate"), (diagnostic_id, "diagnostic")):
        postgres_connection.execute(
            """
            INSERT INTO check_execution
                (id, retailer_id, run_date, run_id, kind, status)
            VALUES (%s, %s, %s, %s, %s, 'running')
            """,
            (execution_id, retailer_id, run_date, run_id, kind),
        )

    postgres_connection.execute(
        "UPDATE scrape_run SET gate_check_execution_id = %s WHERE id = %s",
        (gate_id, run_id),
    )
    with pytest.raises(psycopg.errors.CheckViolation):
        postgres_connection.execute(
            """
            INSERT INTO check_execution
                (retailer_id, run_date, run_id, kind, status)
            VALUES (%s, %s, %s, 'rules', 'running')
            """,
            (retailer_id, run_date, run_id),
        )
