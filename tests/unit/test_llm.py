from typing import Any

import pytest
from fakes import FakeClient

from bqscraper.health.llm import (
    PageCheck,
    ProductReview,
    ReviewOutput,
    TitleSuggestions,
    _page_finding,
    _request,
    _Sample,
    ground_title,
    pack_conflict,
)

TITLE = "Acme HX-200 10m Garden Hose Pack of 2"
NONE = TitleSuggestions(brand=None, model_number=None, size=None, pack_quantity=None)
SAMPLE: _Sample = {
    "product_id": "1",
    "parsed": {"name": TITLE, "price": "19"},
    "sources": {"price": "jsonld"},
    "page_excerpt": "Price | GBP 17",
    "excerpt_issue": None,
}


def test_title_attributes_must_be_whole_spans_of_the_title() -> None:
    suggestions = TitleSuggestions(
        brand="acme", model_number="HX-2", size="10m", pack_quantity="Pack of 2"
    )
    accepted, rejected = ground_title(suggestions, TITLE)
    assert accepted == {"brand": "Acme", "size": "10m", "pack_quantity": "Pack of 2"}
    assert rejected == {"model_number": "not_in_title"}


def test_size_needs_a_unit_and_pack_needs_a_count() -> None:
    suggestions = TitleSuggestions(
        brand=None, model_number=None, size="Garden", pack_quantity="Hose"
    )
    _, rejected = ground_title(suggestions, TITLE)
    assert rejected == {"size": "size_without_unit", "pack_quantity": "pack_without_count"}


def test_title_pack_count_is_cross_checked_against_the_spec_table() -> None:
    assert pack_conflict("2 Pack", "1") == {"title": "2 Pack", "spec": "1"}
    assert pack_conflict("Pair", "1") == {"title": "Pair", "spec": "1"}
    assert pack_conflict("Pack of 2", "2") is None
    assert pack_conflict("Twin", "2") is None
    assert pack_conflict("2 Pack", None) is None


def test_results_must_cover_exactly_the_products_sent() -> None:
    check = PageCheck(verdict="unclear", field=None, quote=None)
    output = ReviewOutput(
        results=[ProductReview(product_id="other", attributes=NONE, page_check=check)]
    )
    client = FakeClient(lambda _: output)
    summary: dict[str, Any] = {}
    assert _request(client, "test", [SAMPLE], summary) == []
    assert summary["status"] == "error"
    assert client.requests[0]["store"] is False


@pytest.mark.parametrize(
    ("field", "quote"),
    [("price", "GBP 42"), ("stock_level", "GBP 17"), ("price", " ")],
)
def test_page_mismatch_without_grounded_evidence_is_unclear(field: str, quote: str) -> None:
    assert _page_finding(PageCheck(verdict="mismatch", field=field, quote=quote), SAMPLE) == {
        "verdict": "unclear",
        "reason": "unsupported_field_or_quote",
    }
