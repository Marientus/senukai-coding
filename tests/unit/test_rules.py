from decimal import Decimal
from typing import Any

from bqscraper.health.rules import RunData, evaluate, passed


def _product(pid: int, **overrides: Any) -> dict[str, Any]:
    row = {
        "retailer_product_id": str(pid),
        "product_id": pid,
        "outcome": "ok",
        "name": f"Widget {pid}",
        "brand": "Acme",
        "ean": None,
        "price": Decimal("10.00"),
        "currency": "GBP",
        "was_price": None,
        "seller_type": "first_party",
        "is_available": True,
        "offers": [{"offer_key": "a", "availability": "in_stock"}],
        "product_url": f"https://www.diy.com/departments/w/{pid}_BQ.prd",
        "image_url": "https://media.diy.com/w.jpg",
        "category_path": ["Home"],
        "field_sources": {"price": "jsonld"},
        "issues": [],
    }
    row.update(overrides)
    return row


CATEGORY = {
    "name": "widgets",
    "advertised_total": 100,
    "discovered": 100,
    "complete": True,
    "stop_reason": "last_page",
}


def _checks(products: list[dict[str, Any]], baseline: Any = None, **category: Any) -> dict:
    data = RunData(products, [{**CATEGORY, **category}], baseline)
    return {check.name: check for check in evaluate(data)}


def test_clean_first_run_passes_and_skips_baseline_checks() -> None:
    checks = _checks([_product(i) for i in range(100)])
    assert passed(list(checks.values()))
    assert checks["fill_drift"].status == "skipped"
    assert checks["volume_drift"].status == "skipped"


def test_sold_out_product_without_price_is_still_complete() -> None:
    sold_out = _product(
        1,
        price=None,
        is_available=False,
        offers=[{"offer_key": "a", "availability": "out_of_stock"}],
    )
    checks = _checks([sold_out] + [_product(i) for i in range(2, 101)])
    assert checks["completeness"].metric == 100


def test_missing_prices_block_publication() -> None:
    products = [_product(i, price=None) if i < 5 else _product(i) for i in range(100)]
    checks = _checks(products)
    assert checks["completeness"].status == "failed"
    assert not passed(list(checks.values()))


def test_incomplete_discovery_blocks_publication() -> None:
    checks = _checks([_product(i) for i in range(100)], complete=False, stop_reason="http_404")
    assert checks["discovery"].status == "failed"
    assert checks["discovery"].details["problems"] == {"widgets": "stopped: http_404"}


def test_layout_change_is_caught_by_fill_drift_against_the_baseline() -> None:
    baseline = [_product(i) for i in range(100)]
    current = [_product(i, image_url=None) if i < 20 else _product(i) for i in range(100)]
    checks = _checks(current, baseline)
    assert checks["fill_drift"].status == "failed"
    assert checks["fill_drift"].details["drift_pp"]["image_url"] == -20


def test_structured_data_falling_back_to_css_warns_even_when_fill_is_flat() -> None:
    baseline = [_product(i) for i in range(100)]
    css = {"price": "css"}
    current = [_product(i, field_sources=css) if i < 10 else _product(i) for i in range(100)]
    checks = _checks(current, baseline)
    assert checks["fill_drift"].status == "passed"
    assert checks["source_drift"].status == "warning"
    assert checks["source_drift"].details["source_pp"]["price"] == {"css": 10, "jsonld": -10}
    assert passed(list(checks.values()))


def test_displayed_price_mismatch_blocks_publication() -> None:
    issue = {"field": "price", "code": "price_display_mismatch", "detail": ""}
    products = [_product(i, issues=[issue]) if i < 2 else _product(i) for i in range(100)]
    assert _checks(products)["price_display"].status == "failed"


def test_implausible_discount_is_a_warning_not_a_block() -> None:
    products = [
        _product(i, price=Decimal("1"), was_price=Decimal("100")) if i < 5 else _product(i)
        for i in range(100)
    ]
    checks = _checks(products)
    assert checks["plausibility"].status == "warning"
    assert checks["plausibility"].details["reasons"] == {"discount_above_maximum": 5}
    assert passed(list(checks.values()))
