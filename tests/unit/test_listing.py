import json

import pytest
from fixture_loader import fixture_meta

from bqscraper.parse.listing import parse_listing


def test_real_category_page_yields_products_and_pagination(fixture_bytes) -> None:
    page = parse_listing(
        fixture_bytes("category_page"),
        fixture_meta("category_page")["url"],
    )

    assert len(page.product_ids) == 48
    assert page.product_ids[0] == "0718468254711"
    assert page.next_page_url == (
        "https://www.diy.com/heating-plumbing-cooling/air-treatment/cooling.cat?page=2"
    )
    # The visible text says "Showing 49 of 1052" (one sponsored tile); embedded paging is organic.
    assert page.displayed_count == 48
    assert page.advertised_total == 1051
    assert page.terminal_evidence is None


def test_duplicate_product_links_are_deduplicated_and_total_proves_terminal() -> None:
    html = """
        <a href="/departments/widget/00123_BQ.prd?utm_source=listing">Widget</a>
        <a href="https://www.diy.com/departments/widget/00123_BQ.prd">Widget image</a>
        <p>Showing 1 of 1 products</p>
    """

    page = parse_listing(html, "https://www.diy.com/category/widgets.cat")

    assert page.product_ids == ("00123",)
    assert page.product_urls == ("https://www.diy.com/departments/widget/00123_BQ.prd",)
    assert page.displayed_count == 1
    assert page.terminal_evidence == "advertised_total_reached"


def test_no_next_link_without_full_advertised_count_is_not_terminal() -> None:
    html = """
        <a href="/departments/widget/00123_BQ.prd">Widget</a>
        <p>Showing 1 of 2 products</p>
    """

    page = parse_listing(html, "https://www.diy.com/category/widgets.cat")

    assert page.displayed_count == 1
    assert page.terminal_evidence is None


def test_product_page_cannot_be_used_as_listing_url() -> None:
    with pytest.raises(ValueError, match="category"):
        parse_listing("<html></html>", "https://www.diy.com/departments/widget/123_BQ.prd")


def _plp_page(first: int, last: int, total: int, product_count: int) -> str:
    flat = [
        {"_1": 2},
        "loaderData",
        {"_3": 4},
        "routes/plp",
        {"_5": 6},
        "lister",
        {"_7": 8},
        "meta",
        {"_9": 10},
        "paging",
        {"_11": 12, "_13": 14, "_15": 16},
        "firstRecord",
        first,
        "lastRecord",
        last,
        "totalResults",
        total,
    ]
    state = json.dumps(json.dumps(flat) + "\n")
    links = "".join(
        f'<a href="/departments/widget/{100 + n}_BQ.prd">Widget</a>' for n in range(product_count)
    )
    return (
        f"{links}<p>Showing {product_count + 8} of {total + 8} products</p>"
        f"<script>window.__reactRouterContext.streamController.enqueue({state});</script>"
    )


def test_embedded_paging_proves_last_page_despite_sponsored_counts() -> None:
    page = parse_listing(_plp_page(49, 96, 96, 48), "https://www.diy.com/category/widgets.cat")

    assert page.displayed_count == 96
    assert page.advertised_total == 96
    assert page.terminal_evidence == "advertised_total_reached"


def test_embedded_paging_with_missing_product_links_is_not_terminal() -> None:
    page = parse_listing(_plp_page(49, 96, 96, 47), "https://www.diy.com/category/widgets.cat")

    assert page.terminal_evidence is None
