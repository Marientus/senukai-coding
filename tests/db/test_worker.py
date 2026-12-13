from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest

from bqscraper.db.frontier import NewTask, TaskStage, enqueue_tasks, non_terminal_task_count
from bqscraper.db.origin_limiter import OriginRefusedError
from bqscraper.fetch import FetchResult, FixtureFetcher
from bqscraper.models import Outcome
from bqscraper.parse.product import ProductParseError
from bqscraper.worker import CrawlWorker

pytestmark = pytest.mark.db

_CATEGORY_URLS = (
    "https://www.diy.com/category/one.cat",
    "https://www.diy.com/category/two.cat",
)
_PRODUCT_URLS = {
    "12345": "https://www.diy.com/departments/widget/12345_BQ.prd",
    "67890": "https://www.diy.com/departments/widget/67890_BQ.prd",
}


def _seed_run(
    connection: psycopg.Connection,
    *,
    categories: tuple[str, ...] = (),
) -> tuple[UUID, UUID, date, dict[str, UUID]]:
    retailer_id = uuid4()
    run_id = uuid4()
    run_date = date(2026, 12, 12)
    connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    connection.execute(
        """
        INSERT INTO scrape_run
            (id, retailer_id, run_date, kind, coordinator_generation, config_hash, scope_hash)
        VALUES (%s, %s, %s, 'manual', 0, %s, %s)
        """,
        (run_id, retailer_id, run_date, "a" * 64, "b" * 64),
    )
    category_ids: dict[str, UUID] = {}
    for index, url in enumerate(categories, start=1):
        category_id = uuid4()
        category_ids[url] = category_id
        connection.execute(
            "INSERT INTO category (id, retailer_id, url, name) VALUES (%s, %s, %s, %s)",
            (category_id, retailer_id, url, f"Category {index}"),
        )
        connection.execute(
            """
            INSERT INTO run_category_coverage (retailer_id, run_date, run_id, category_id)
            VALUES (%s, %s, %s, %s)
            """,
            (retailer_id, run_date, run_id, category_id),
        )
    connection.commit()
    return retailer_id, run_id, run_date, category_ids


def _task(
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
    *,
    stage: TaskStage,
    canonical_key: str,
    url: str,
    category_id: UUID | None = None,
    priority: int = 10,
) -> NewTask:
    return NewTask(
        retailer_id=retailer_id,
        run_date=run_date,
        run_id=run_id,
        stage=stage,
        canonical_key=canonical_key,
        url=url,
        original_url=url,
        category_id=category_id,
        priority=priority,
    )


def _response(
    url: str,
    body: bytes,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> FetchResult:
    return FetchResult(
        requested_url=url,
        final_url=url,
        status=status,
        headers={"Content-Type": "text/html", **(headers or {})},
        body=body,
    )


def _listing(*, product_ids: tuple[str, ...], total: int, next_page: str | None = None) -> bytes:
    links = "".join(
        f'<a href="/departments/widget/{product_id}_BQ.prd">Product {product_id}</a>'
        for product_id in product_ids
    )
    next_link = f'<a href="{next_page}">Next</a>' if next_page else ""
    return f"{links}{next_link}<p>Showing {len(product_ids)} of {total} products</p>".encode()


def _product_page(url: str, name: str) -> bytes:
    return (
        '<script type="application/ld+json">'
        f'{{"@context":"https://schema.org","@type":"Product","url":"{url}","name":"{name}"}}'
        "</script>"
    ).encode()


def test_fixture_worker_crawls_two_categories_and_fences_discovery_writes(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id, run_id, run_date, category_ids = _seed_run(
        postgres_connection,
        categories=_CATEGORY_URLS,
    )
    page_two_url = f"{_CATEGORY_URLS[0]}?page=2"
    initial_tasks = (
        _task(
            retailer_id,
            run_id,
            run_date,
            stage="category",
            canonical_key=_CATEGORY_URLS[0],
            url=_CATEGORY_URLS[0],
            category_id=category_ids[_CATEGORY_URLS[0]],
        ),
        _task(
            retailer_id,
            run_id,
            run_date,
            stage="category",
            canonical_key=_CATEGORY_URLS[1],
            url=_CATEGORY_URLS[1],
            category_id=category_ids[_CATEGORY_URLS[1]],
        ),
    )
    assert enqueue_tasks(postgres_connection, initial_tasks) == 2

    responses = {
        _CATEGORY_URLS[0]: _response(
            _CATEGORY_URLS[0],
            _listing(product_ids=("12345",), total=2, next_page="?page=2"),
        ),
        _CATEGORY_URLS[1]: _response(
            _CATEGORY_URLS[1],
            _listing(product_ids=("12345",), total=1),
        ),
        page_two_url: _response(
            page_two_url,
            _listing(product_ids=("12345", "67890"), total=2),
        ),
        _PRODUCT_URLS["12345"]: _response(
            _PRODUCT_URLS["12345"], _product_page(_PRODUCT_URLS["12345"], "Widget 12345")
        ),
        _PRODUCT_URLS["67890"]: _response(
            _PRODUCT_URLS["67890"], _product_page(_PRODUCT_URLS["67890"], "Widget 67890")
        ),
    }
    fetcher = FixtureFetcher(responses)
    worker = CrawlWorker(
        postgres_connection,
        run_id=run_id,
        fetcher=fetcher,
        archive_root=tmp_path / "archive",
        robots_allowed=lambda _url: True,
        clock=lambda: datetime(2026, 12, 12, tzinfo=UTC),
    )

    results = []
    while (result := worker.process_one()) is not None:
        results.append(result)

    assert len(results) == 5
    assert non_terminal_task_count(postgres_connection, run_id) == 0
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM crawl_task WHERE run_id = %s AND state = 'done'", (run_id,)
        ).fetchone()[0]
        == 5
    )
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM staged_observation WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == 2
    )
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM run_product WHERE run_id = %s AND outcome = 'ok'", (run_id,)
        ).fetchone()[0]
        == 2
    )
    coverage = postgres_connection.execute(
        """
        SELECT category_id, discovered, pages, discovery_complete
        FROM run_category_coverage
        WHERE run_id = %s
        ORDER BY category_id
        """,
        (run_id,),
    ).fetchall()
    assert {row[0]: (row[1], row[2], row[3]) for row in coverage} == {
        category_ids[_CATEGORY_URLS[0]]: (2, 2, True),
        category_ids[_CATEGORY_URLS[1]]: (1, 1, True),
    }
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM run_product_membership WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == 3
    )
    product_refs = postgres_connection.execute(
        "SELECT raw_object_ref FROM staged_observation WHERE run_id = %s", (run_id,)
    ).fetchall()
    assert all((tmp_path / "archive" / ref[0]).is_file() for ref in product_refs)
    assert len(fetcher.requested_urls) == 5


def test_product_parse_failure_is_recorded_as_an_outcome(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id, run_id, run_date, _ = _seed_run(postgres_connection)
    enqueue_tasks(
        postgres_connection,
        (
            _task(
                retailer_id,
                run_id,
                run_date,
                stage="product",
                canonical_key="12345",
                url=_PRODUCT_URLS["12345"],
            ),
        ),
    )
    fetcher = FixtureFetcher({_PRODUCT_URLS["12345"]: _response(_PRODUCT_URLS["12345"], b"<html>")})

    def broken_parser(_body: bytes, _url: str, _observed_at: datetime):
        raise ProductParseError("fixture cannot be parsed")

    worker = CrawlWorker(
        postgres_connection,
        run_id=run_id,
        fetcher=fetcher,
        archive_root=tmp_path / "archive",
        robots_allowed=lambda _url: True,
        product_parser=broken_parser,
    )

    result = worker.process_one()

    assert result is not None
    assert result.outcome is Outcome.parse_failed
    assert (
        postgres_connection.execute(
            "SELECT outcome FROM run_product WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == "parse_failed"
    )
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM staged_observation WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == 0
    )
    assert non_terminal_task_count(postgres_connection, run_id) == 0


def test_refusal_is_archived_recorded_and_stops_the_worker(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id, run_id, run_date, _ = _seed_run(postgres_connection)
    enqueue_tasks(
        postgres_connection,
        (
            _task(
                retailer_id,
                run_id,
                run_date,
                stage="product",
                canonical_key="12345",
                url=_PRODUCT_URLS["12345"],
                priority=1,
            ),
            _task(
                retailer_id,
                run_id,
                run_date,
                stage="product",
                canonical_key="67890",
                url=_PRODUCT_URLS["67890"],
                priority=2,
            ),
        ),
    )
    fetcher = FixtureFetcher(
        {
            _PRODUCT_URLS["12345"]: _response(
                _PRODUCT_URLS["12345"],
                b"Access Denied",
                status=503,
                headers={"Retry-After": "120"},
            ),
            _PRODUCT_URLS["67890"]: _response(
                _PRODUCT_URLS["67890"], _product_page(_PRODUCT_URLS["67890"], "Widget")
            ),
        }
    )
    worker = CrawlWorker(
        postgres_connection,
        run_id=run_id,
        fetcher=fetcher,
        archive_root=tmp_path / "archive",
        robots_allowed=lambda _url: True,
    )

    with pytest.raises(OriginRefusedError):
        worker.process_one()

    assert fetcher.requested_urls == [_PRODUCT_URLS["12345"]]
    assert (
        postgres_connection.execute(
            "SELECT refusal_state FROM origin_state WHERE origin = 'https://www.diy.com'"
        ).fetchone()[0]
        is True
    )
    assert (
        postgres_connection.execute(
            "SELECT cooldown_until FROM origin_state WHERE origin = 'https://www.diy.com'"
        ).fetchone()[0]
        is not None
    )
    assert (
        postgres_connection.execute(
            "SELECT outcome FROM run_product WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == "refused"
    )
    refusal_ref = postgres_connection.execute(
        "SELECT raw_object_ref FROM run_product WHERE run_id = %s", (run_id,)
    ).fetchone()[0]
    assert (tmp_path / "archive" / refusal_ref).is_file()
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM crawl_task WHERE run_id = %s AND state = 'retry_wait'",
            (run_id,),
        ).fetchone()[0]
        == 1
    )
    assert non_terminal_task_count(postgres_connection, run_id) == 2


def test_robots_denial_skips_without_fetching(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id, run_id, run_date, _ = _seed_run(postgres_connection)
    enqueue_tasks(
        postgres_connection,
        (
            _task(
                retailer_id,
                run_id,
                run_date,
                stage="product",
                canonical_key="12345",
                url=_PRODUCT_URLS["12345"],
            ),
        ),
    )
    fetcher = FixtureFetcher({_PRODUCT_URLS["12345"]: _response(_PRODUCT_URLS["12345"], b"unused")})
    worker = CrawlWorker(
        postgres_connection,
        run_id=run_id,
        fetcher=fetcher,
        archive_root=tmp_path / "archive",
        robots_allowed=lambda _url: False,
    )

    result = worker.process_one()

    assert result is not None
    assert result.outcome is Outcome.skipped_robots
    assert fetcher.requested_urls == []
    assert (
        postgres_connection.execute(
            "SELECT state FROM crawl_task WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == "skipped_robots"
    )
    assert (
        postgres_connection.execute(
            "SELECT outcome FROM run_product WHERE run_id = %s", (run_id,)
        ).fetchone()[0]
        == "skipped_robots"
    )
