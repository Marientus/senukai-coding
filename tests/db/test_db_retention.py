from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from bqscraper.archive import archive_body
from bqscraper.db.frontier import NewTask, enqueue_tasks
from bqscraper.retention import prune_retained_data

pytestmark = pytest.mark.db


def test_retention_prunes_only_old_run_data_and_collects_unreferenced_archive(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id = uuid4()
    run_id = uuid4()
    product_id = uuid4()
    category_id = uuid4()
    run_date = date(2024, 1, 1)
    archive = archive_body(tmp_path / "archive", b"captured product page")
    postgres_connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    postgres_connection.execute(
        """
        INSERT INTO scrape_run (
            id, retailer_id, run_date, kind, status, coordinator_generation,
            config_hash, scope_hash
        )
        VALUES (%s, %s, %s, 'manual', 'aborted', 0, %s, %s)
        """,
        (run_id, retailer_id, run_date, "a" * 64, "b" * 64),
    )
    postgres_connection.execute(
        "INSERT INTO category (id, retailer_id, url, name) VALUES (%s, %s, %s, 'Widgets')",
        (category_id, retailer_id, "https://www.diy.com/category/widgets.cat"),
    )
    postgres_connection.execute(
        """
        INSERT INTO run_category_coverage (
            retailer_id, run_date, run_id, category_id, evidence
        )
        VALUES (%s, %s, %s, %s, %s)
        """,
        (
            retailer_id,
            run_date,
            run_id,
            category_id,
            Jsonb({"last_listing_object_ref": archive.object_ref}),
        ),
    )
    postgres_connection.execute(
        """
        INSERT INTO product (id, retailer_id, retailer_product_id)
        VALUES (%s, %s, '12345')
        """,
        (product_id, retailer_id),
    )
    postgres_connection.execute(
        """
        INSERT INTO run_product_membership (
            retailer_id, run_date, run_id, category_id, product_id
        )
        VALUES (%s, %s, %s, %s, %s)
        """,
        (retailer_id, run_date, run_id, category_id, product_id),
    )
    postgres_connection.execute(
        """
        INSERT INTO run_product (
            retailer_id, run_date, run_id, product_id, outcome, raw_object_ref
        )
        VALUES (%s, %s, %s, %s, 'parse_failed', %s)
        """,
        (retailer_id, run_date, run_id, product_id, archive.object_ref),
    )
    postgres_connection.execute(
        """
        INSERT INTO staged_observation (
            retailer_id, run_date, run_id, product_id, product_url,
            content_hash, raw_object_ref
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            retailer_id,
            run_date,
            run_id,
            product_id,
            "https://www.diy.com/departments/widget/12345_BQ.prd",
            "b" * 64,
            archive.object_ref,
        ),
    )
    postgres_connection.commit()
    enqueue_tasks(
        postgres_connection,
        (
            NewTask(
                retailer_id=retailer_id,
                run_date=run_date,
                run_id=run_id,
                stage="category",
                canonical_key="https://www.diy.com/category/widgets.cat",
                url="https://www.diy.com/category/widgets.cat",
                original_url="https://www.diy.com/category/widgets.cat",
                category_id=category_id,
            ),
        ),
    )

    result = prune_retained_data(
        postgres_connection,
        tmp_path / "archive",
        now=datetime(2026, 12, 12, tzinfo=UTC),
        batch_size=1,
        max_batches=3,
        archive_minimum_age=timedelta(0),
    )

    assert dict(result.deleted_rows) == {
        "crawl_task": 1,
        "staged_observation": 1,
        "run_product": 1,
        "run_product_membership": 1,
        "run_category_coverage": 1,
    }
    assert len(result.archive.deleted_objects) == 1
    assert not (tmp_path / "archive" / archive.object_ref).exists()
    assert postgres_connection.execute(
        "SELECT status FROM scrape_run WHERE id = %s",
        (run_id,),
    ).fetchone() == ("aborted",)
    assert postgres_connection.execute(
        "SELECT retailer_product_id FROM product WHERE id = %s",
        (product_id,),
    ).fetchone() == ("12345",)
