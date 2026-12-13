from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from bqscraper.db.origin_limiter import OriginRefusedError
from bqscraper.fetch import FetchResult, FixtureFetcher
from bqscraper.runner import run_live_crawl

pytestmark = [pytest.mark.db, pytest.mark.pipeline]

_CATEGORY_URL = "https://www.diy.com/category/widgets.cat"
_PRODUCT_URL = "https://www.diy.com/departments/widget/12345_BQ.prd"


def _html_response(url: str, body: bytes) -> FetchResult:
    return FetchResult(url, url, 200, {"Content-Type": "text/html"}, body)


def test_live_runner_uses_category_discovery_and_health_gate(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id = uuid4()
    postgres_connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    postgres_connection.commit()
    product = (
        '{"@context":"https://schema.org","@type":"Product",'
        f'"url":"{_PRODUCT_URL}","name":"Widget 12345",'
        '"brand":{"@type":"Brand","name":"Acme Tools"},'
        '"image":["https://media.diy.com/is/image/widget-12345"],'
        '"category":"Tools",'
        '"offers":{"@type":"Offer","price":"12.50","priceCurrency":"GBP",'
        '"availability":"https://schema.org/InStock",'
        '"seller":{"@type":"Organization","name":"B&Q"}}}'
    )
    category = (f'<a href="{_PRODUCT_URL}">Widget 12345</a><p>Showing 1 of 1 products</p>').encode()
    product_html = f'<script type="application/ld+json">{product}</script>'.encode()
    robots = b"User-agent: *\nAllow: /\n"
    fetcher = FixtureFetcher(
        {
            "https://www.diy.com/robots.txt": _html_response(
                "https://www.diy.com/robots.txt", robots
            ),
            _CATEGORY_URL: _html_response(_CATEGORY_URL, category),
            _PRODUCT_URL: _html_response(_PRODUCT_URL, product_html),
        }
    )

    result = run_live_crawl(
        postgres_connection,
        category_urls=(_CATEGORY_URL,),
        archive_root=tmp_path / "archive",
        fetcher=fetcher,
    )

    assert result.gate.status == "passed"
    assert result.products == 1
    assert result.categories == 1
    assert set(fetcher.requested_urls) == {
        "https://www.diy.com/robots.txt",
        _CATEGORY_URL,
        _PRODUCT_URL,
    }
    assert postgres_connection.execute(
        """
        SELECT run.status, run.scope->'definition'->>'source',
               coverage.advertised_total, coverage.discovered, coverage.discovery_complete
        FROM scrape_run AS run
        JOIN run_category_coverage AS coverage ON coverage.run_id = run.id
        WHERE run.id = %s
        """,
        (result.run_id,),
    ).fetchone() == ("accepted", "injected-fetcher", 1, 1, True)


def test_live_runner_persists_robots_refusal_and_stops_before_category_fetch(
    postgres_connection: psycopg.Connection,
    tmp_path: Path,
) -> None:
    retailer_id = uuid4()
    postgres_connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    postgres_connection.commit()
    robots_url = "https://www.diy.com/robots.txt"
    fetcher = FixtureFetcher(
        {
            robots_url: FetchResult(
                robots_url,
                robots_url,
                503,
                {"Content-Type": "text/plain"},
                b"Service unavailable",
            ),
            _CATEGORY_URL: _html_response(_CATEGORY_URL, b"must not be requested"),
        }
    )

    with pytest.raises(OriginRefusedError):
        run_live_crawl(
            postgres_connection,
            category_urls=(_CATEGORY_URL,),
            archive_root=tmp_path / "archive",
            fetcher=fetcher,
        )

    assert fetcher.requested_urls == [robots_url]
    assert postgres_connection.execute(
        "SELECT refusal_state FROM origin_state WHERE origin = 'https://www.diy.com'"
    ).fetchone() == (True,)
    assert postgres_connection.execute("SELECT count(*) FROM scrape_run").fetchone() == (0,)
