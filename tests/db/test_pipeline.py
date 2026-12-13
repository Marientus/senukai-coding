from __future__ import annotations

import importlib.util
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from bqscraper.cli import main
from bqscraper.coordinator import CategorySeed, Coordinator, RunSpec
from bqscraper.fetch import FetchResult, FixtureFetcher
from bqscraper.models import Outcome
from bqscraper.reparse import reparse_published_run
from bqscraper.worker import CrawlWorker

pytestmark = [pytest.mark.db, pytest.mark.pipeline]

_CATEGORY_URL = "https://www.diy.com/category/widgets.cat"
_PRODUCT_URL = "https://www.diy.com/departments/widget/12345_BQ.prd"


def test_demo_script_creates_isolated_frozen_runs(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "demo_run.py"
    spec = importlib.util.spec_from_file_location("demo_run", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    first = module.create_demo_run(postgres_connection, archive_root=tmp_path)
    second = module.create_demo_run(postgres_connection, archive_root=tmp_path)

    assert first.status == second.status == "passed"
    assert first.run_id != second.run_id
    assert postgres_connection.execute(
        """
        SELECT retailer.code, run.status, run.scope->'definition'->>'source',
               observation.name, observation.price
        FROM scrape_run AS run
        JOIN retailer ON retailer.id = run.retailer_id
        JOIN staged_observation AS observation ON observation.run_id = run.id
        WHERE run.id = %s
        """,
        (first.run_id,),
    ).fetchone() == (
        "bq-demo",
        "accepted",
        "synthetic-offline-demo",
        "Synthetic demo cordless drill",
        Decimal("12.50"),
    )
    assert postgres_connection.execute(
        "SELECT count(*) FROM retailer WHERE code = 'bq'"
    ).fetchone() == (0,)


def _response(url: str, body: bytes) -> FetchResult:
    return FetchResult(
        requested_url=url,
        final_url=url,
        status=200,
        headers={"Content-Type": "text/html"},
        body=body,
    )


def _listing() -> bytes:
    return b'<a href="/departments/widget/12345_BQ.prd">Widget</a><p>Showing 1 of 1 products</p>'


def _product(price: Decimal) -> bytes:
    jsonld = (
        '{"@context":"https://schema.org","@type":"Product",'
        f'"url":"{_PRODUCT_URL}","name":"Widget 12345",'
        '"brand":{"@type":"Brand","name":"Acme Tools"},'
        '"image":["https://media.diy.com/is/image/widget-12345"],'
        '"category":"Tools",'
        '"offers":{"@type":"Offer","price":"'
        f"{price:.2f}"
        '","priceCurrency":"GBP","availability":"https://schema.org/InStock",'
        '"seller":{"@type":"Organization","name":"B&Q"}}}'
    )
    return f'<script type="application/ld+json">{jsonld}</script>'.encode()


def _collect_fixture_run(
    connection: psycopg.Connection,
    *,
    retailer_id: UUID,
    run_date: date,
    price: Decimal,
    archive_root: Path,
) -> UUID:
    spec = RunSpec(
        retailer_id=retailer_id,
        run_date=run_date,
        kind="manual",
        categories=(CategorySeed(_CATEGORY_URL, "Widgets"),),
        scope={"country": "UK"},
        robots_hash="c" * 64,
        parser_version="pipeline-test-v1",
    )
    with Coordinator(connection, retailer_id) as coordinator:
        run = coordinator.create_or_resume(spec)
        worker = CrawlWorker(
            connection,
            run_id=run.run_id,
            fetcher=FixtureFetcher(
                {
                    _CATEGORY_URL: _response(_CATEGORY_URL, _listing()),
                    _PRODUCT_URL: _response(_PRODUCT_URL, _product(price)),
                }
            ),
            archive_root=archive_root,
            robots_allowed=lambda _url: True,
            clock=lambda: datetime.combine(run_date, datetime.min.time(), tzinfo=UTC),
        )
        results = []
        while (result := worker.process_one()) is not None:
            results.append(result)
        assert len(results) == 2
        assert all(result.outcome is Outcome.ok for result in results)
        coordinator.collect(run.run_id)
    return run.run_id


def test_offline_pipeline_publishes_two_runs_with_real_price_diff(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    retailer_id = uuid4()
    postgres_connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    postgres_connection.commit()
    first_run = _collect_fixture_run(
        postgres_connection,
        retailer_id=retailer_id,
        run_date=date(2026, 12, 1),
        price=Decimal("10.00"),
        archive_root=tmp_path / "archive",
    )
    monkeypatch.setenv(
        "DATABASE_URL",
        make_conninfo(
            os.environ["TEST_DATABASE_URL"],
            dbname=postgres_connection.info.dbname,
        ),
    )

    assert main(["health", "--run", str(first_run)]) == 0
    assert '"status": "passed"' in capsys.readouterr().out
    assert main(["publish", "--run", str(first_run)]) == 0

    second_run = _collect_fixture_run(
        postgres_connection,
        retailer_id=retailer_id,
        run_date=date(2026, 12, 2),
        price=Decimal("12.00"),
        archive_root=tmp_path / "archive",
    )
    assert main(["health", "--run", str(second_run)]) == 0
    assert main(["publish", "--run", str(second_run)]) == 0
    assert main(["report", "--run", str(second_run), "--output", str(tmp_path / "runs")]) == 0
    assert "Exported run to" in capsys.readouterr().out

    change = postgres_connection.execute(
        """
        SELECT event, changed_fields
        FROM product_event
        WHERE run_id = %s
        """,
        (second_run,),
    ).fetchone()
    assert change == ("changed", ["price", "seller/offers"])
    current_price = postgres_connection.execute(
        """
        SELECT version.price
        FROM v_product_state AS state
        JOIN product_version AS version
          ON version.run_date = state.version_run_date
         AND version.run_id = state.version_run_id
         AND version.product_id = state.product_id
        WHERE state.retailer_id = %s
        """,
        (retailer_id,),
    ).fetchone()
    assert current_price == (Decimal("12.00"),)
    report_path = tmp_path / "runs" / str(second_run)
    assert (report_path / "report.md").is_file()
    assert (report_path / "products.jsonl").is_file()
    assert (report_path / "health.json").is_file()

    original_checked_at = postgres_connection.execute(
        "SELECT checked_at FROM run_product WHERE run_id = %s",
        (first_run,),
    ).fetchone()[0]
    postgres_connection.commit()
    reparsed = reparse_published_run(
        postgres_connection,
        first_run,
        archive_root=tmp_path / "archive",
        run_date=date(2026, 12, 3),
    )

    assert reparsed.gate.status == "passed"
    assert reparsed.publication.newly_published is True
    assert postgres_connection.execute(
        "SELECT kind, source_run_id, status FROM scrape_run WHERE id = %s",
        (reparsed.run_id,),
    ).fetchone() == ("reparse", first_run, "published")
    assert postgres_connection.execute(
        "SELECT checked_at FROM run_product WHERE run_id = %s",
        (reparsed.run_id,),
    ).fetchone() == (original_checked_at,)
