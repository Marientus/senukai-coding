import json
from decimal import Decimal
from typing import Any

import pytest
from fakes import CATEGORY, PDP_FIXTURES, FakeClient, FakeFetcher, fixture_site, listing_html
from fixture_loader import fixture_meta
from psycopg import Connection

from bqscraper.crawl import crawl
from bqscraper.fetch import ReplayFetcher
from bqscraper.health.llm import (
    PageCheck,
    ProductReview,
    ReviewOutput,
    TitleSuggestions,
    review_products,
)
from bqscraper.health.rules import passed, run_gate
from bqscraper.parser_repair import _SelectorSuggestion, propose_parser_repair
from bqscraper.publish import publish
from bqscraper.report import export_run
from bqscraper.urls import product_id_from_url

pytestmark = pytest.mark.db


def _status(connection: Connection[Any], run_id: object) -> str:
    row = connection.execute("SELECT status FROM scrape_run WHERE id = %s", (run_id,)).fetchone()
    assert row is not None
    return str(row[0])


def test_crawl_gate_publish_and_change_detection(postgres_connection, tmp_path) -> None:
    connection = postgres_connection
    fetcher = FakeFetcher(fixture_site(), tmp_path / "first.warc.gz")
    first = crawl(connection, fetcher, [CATEGORY])
    fetcher.close()

    assert _status(connection, first) == "collected"
    category = connection.execute(
        "SELECT discovered, pages, complete, advertised_total FROM run_category"
    ).fetchone()
    assert category == (3, 2, True, 3)
    assert passed(run_gate(connection, first)), connection.execute(
        "SELECT name, details FROM health_check WHERE status = 'failed'"
    ).fetchall()
    assert publish(connection, first) == {"new": 3, "changed": 0, "gone": 0, "returned": 0}

    # Replaying the first run's WARC reproduces it; then simulate a price change before publishing.
    second = crawl(connection, ReplayFetcher(tmp_path / "first.warc.gz"), [CATEGORY])
    assert _status(connection, second) == "collected"
    connection.execute(
        """
        UPDATE observation SET price = price + 1
        WHERE run_id = %s AND product_id = (SELECT min(product_id) FROM observation
                                            WHERE run_id = %s AND price IS NOT NULL)
        """,
        (second, second),
    )
    connection.commit()
    assert publish(connection, second) == {"new": 0, "changed": 1, "gone": 0, "returned": 0}
    fields = connection.execute(
        "SELECT changed_fields FROM product_change WHERE run_id = %s", (second,)
    ).fetchone()
    assert fields == (["price"],)
    baseline = connection.execute(
        "SELECT baseline_run_id FROM scrape_run WHERE id = %s", (second,)
    ).fetchone()
    assert baseline == (first,)

    report = export_run(connection, second, tmp_path / "out")
    assert len((report / "products.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    assert "| widgets | 2 | 3 | 0 | 3 | yes |" in (report / "report.md").read_text(encoding="utf-8")


def test_history_records_gone_and_returned_products(postgres_connection, tmp_path) -> None:
    connection = postgres_connection
    full = fixture_site()
    urls = [fixture_meta(name)["url"] for name in PDP_FIXTURES]
    # The category shrinks to two products, then the third comes back.
    reduced = {**full, CATEGORY: (200, listing_html(urls[:2], 2, 2, None).encode())}
    runs, summaries = [], []
    for name, site in (("first", full), ("second", reduced), ("third", full)):
        fetcher = FakeFetcher(site, tmp_path / f"{name}.warc.gz")
        run_id = crawl(connection, fetcher, [CATEGORY])
        fetcher.close()
        checks = run_gate(connection, run_id)
        failed = [c.name for c in checks if c.blocking and c.status == "failed"]
        if failed:
            # A 3 -> 2 product swing trips volume_drift; publishing needs a named acceptance.
            assert "volume_drift" in failed
            with pytest.raises(ValueError, match="failed blocking checks"):
                publish(connection, run_id)
        runs.append(run_id)
        summaries.append(publish(connection, run_id, accept=failed))

    assert summaries == [
        {"new": 3, "changed": 0, "gone": 0, "returned": 0},
        {"new": 0, "changed": 0, "gone": 1, "returned": 0},
        {"new": 0, "changed": 0, "gone": 0, "returned": 1},
    ]
    history = connection.execute(
        """
        SELECT c.change FROM product_change AS c JOIN product AS p ON p.id = c.product_id
        JOIN scrape_run AS r ON r.id = c.run_id
        WHERE p.retailer_product_id = %s ORDER BY r.published_at
        """,
        (product_id_from_url(urls[2]),),
    ).fetchall()
    assert history == [("new",), ("gone",), ("returned",)]
    accepted = connection.execute(
        "SELECT name FROM health_check WHERE run_id = %s AND details ? 'accepted'", (runs[1],)
    ).fetchall()
    assert ("volume_drift",) in accepted
    report = export_run(connection, runs[1], tmp_path / "out")
    assert "failed (accepted at publish)" in (report / "report.md").read_text(encoding="utf-8")


def test_refusal_stops_the_run(postgres_connection, tmp_path) -> None:
    site = fixture_site()
    product_url = next(url for url in site if url.endswith(".prd"))
    site[product_url] = (503, b"Service unavailable")
    fetcher = FakeFetcher(site, tmp_path / "pages.warc.gz")

    run_id = crawl(postgres_connection, fetcher, [CATEGORY])

    assert _status(postgres_connection, run_id) == "failed"
    assert fetcher.requested[-1] == product_url  # nothing was fetched after the refusal


def test_robots_failure_stops_before_any_page(postgres_connection, tmp_path) -> None:
    site = fixture_site()
    del site["https://www.diy.com/robots.txt"]
    fetcher = FakeFetcher(site, tmp_path / "pages.warc.gz")

    run_id = crawl(postgres_connection, fetcher, [CATEGORY])

    assert _status(postgres_connection, run_id) == "failed"
    assert fetcher.requested == ["https://www.diy.com/robots.txt"]


def test_parser_repair_checks_saved_values(postgres_connection, tmp_path) -> None:
    fetcher = FakeFetcher(fixture_site(), tmp_path / "pages.warc.gz")
    run_id = crawl(postgres_connection, fetcher, [CATEGORY])
    fetcher.close()

    selector = '[data-testid="product-price"]'
    client = FakeClient(lambda _: _SelectorSuggestion(selector=selector, note="price"))
    repair = propose_parser_repair(
        postgres_connection, run_id, "price", model="test", client=client, check_known=True
    )
    assert repair.status == "needs_human_review"
    assert all(Decimal(s["value"]) == Decimal(s["expected"]) for s in repair.samples)


def test_saved_page_review_flags_a_wrong_value_without_changing_the_run(
    postgres_connection, tmp_path
) -> None:
    connection = postgres_connection
    fetcher = FakeFetcher(fixture_site(), tmp_path / "pages.warc.gz")
    run_id = crawl(connection, fetcher, [CATEGORY])
    fetcher.close()
    assert passed(run_gate(connection, run_id))
    connection.execute("UPDATE observation SET price = 99 WHERE price = 17")
    connection.execute("UPDATE observation SET warc_offset = NULL WHERE price = 120.95")

    def review(request: dict[str, Any]) -> ReviewOutput:
        results = []
        for product in json.loads(request["input"][1]["content"])["products"]:
            parsed = product["parsed"]
            excerpt = product["page_excerpt"]
            brand = None
            assert len(excerpt) <= 2_001
            assert "<script" not in excerpt
            if parsed["price"] == "99.00":
                assert product["sources"]["price"] == "jsonld"
                assert "\u00a317" in excerpt and "99.00" not in excerpt
                check = PageCheck(verdict="mismatch", field="price", quote="\u00a317")
                brand = "GoodHome"
            elif parsed["price"] is None:
                quote = "Model name/number | 101CP"
                assert parsed["model_number"] == "101CP" and quote in excerpt
                check = PageCheck(verdict="match", field="model_number", quote=quote)
            else:
                assert parsed["seller_name"] == "Wyld Haus" and not excerpt
                check = PageCheck(verdict="match", field="seller_name", quote="Wyld Haus")
            results.append(
                ProductReview(
                    product_id=product["product_id"],
                    page_check=check,
                    attributes=TitleSuggestions(
                        brand=brand, model_number=None, size=None, pack_quantity=None
                    ),
                )
            )
        return ReviewOutput(results=results)

    client = FakeClient(review)
    summary = review_products(connection, run_id, model="test", client=client)
    assert len(client.requests) == 1
    assert summary["status"] == "complete" and summary["items"] == 3
    assert summary["page_checks"] == {"match": 1, "mismatch": 1, "unclear": 1}
    assert _status(connection, run_id) == "collected"
    assert connection.execute("SELECT price FROM observation WHERE price = 99").fetchone() == (
        Decimal("99.00"),
    )
    assert publish(connection, run_id)["new"] == 3
    report = export_run(connection, run_id, tmp_path / "out")
    checks = json.loads((report / "health.json").read_text(encoding="utf-8"))["checks"]
    llm_checks = [c for c in checks if c["layer"] == "llm"]
    assert llm_checks and all(not c["blocking"] for c in llm_checks)
    findings = [c["details"]["page_check"] for c in llm_checks if c["name"].startswith("title:")]
    assert {
        "verdict": "mismatch",
        "field": "price",
        "quote": "\u00a317",
        "parsed_value": "99.00",
        "source": "jsonld",
    } in findings
    assert {"verdict": "unclear", "reason": "missing_warc_offset"} in findings
    markdown = (report / "report.md").read_text(encoding="utf-8")
    assert "1 match, 1 mismatch, 1 unclear" in markdown
    assert "suspected price mismatch" in markdown
    assert "brand=GoodHome" in markdown
