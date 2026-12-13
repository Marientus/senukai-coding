from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from bqscraper.health.rules import (
    CategoryFacts,
    ProductFacts,
    RuleSnapshot,
    RuleThresholds,
    evaluate_rules,
)


def _product(**overrides: object) -> ProductFacts:
    values: dict[str, object] = {
        "product_id": UUID(int=1),
        "retailer_product_id": "12345",
        "outcome": "ok",
        "name": "Widget",
        "brand": "Brand",
        "ean": None,
        "price": Decimal("12.50"),
        "currency": "GBP",
        "was_price": None,
        "promo_state": "no_promo",
        "promo_label": None,
        "category_path": ("Widgets",),
        "seller_name": "B&Q",
        "seller_type": "first_party",
        "offers": (),
        "is_available": True,
        "product_url": "https://www.diy.com/departments/widget/12345_BQ.prd",
        "image_url": "https://media.diy.com/is/image/12345",
        "field_sources": {"name": "jsonld"},
        "content_hash": "a" * 64,
    }
    values.update(overrides)
    return ProductFacts(**values)  # type: ignore[arg-type]


def _category(**overrides: object) -> CategoryFacts:
    values: dict[str, object] = {
        "category_id": UUID(int=2),
        "url": "https://www.diy.com/category/widgets.cat",
        "name": "Widgets",
        "advertised_total": 1,
        "discovered": 1,
        "fetched": 1,
        "parsed": 1,
        "valid": 1,
        "persisted": 1,
        "fetch_failed": 0,
        "parse_failed": 0,
        "rejected": 0,
        "pages": 1,
        "discovery_complete": True,
        "stop_reason": "advertised_total_reached",
    }
    values.update(overrides)
    return CategoryFacts(**values)  # type: ignore[arg-type]


def _snapshot(
    *,
    products: tuple[ProductFacts, ...] = (_product(),),
    categories: tuple[CategoryFacts, ...] = (_category(),),
    baseline_run_id: UUID | None = None,
    baseline_products: dict[UUID, ProductFacts] | None = None,
    baseline_member_ids: frozenset[UUID] | None = None,
    member_ids: frozenset[UUID] | None = None,
    kind: str = "manual",
) -> RuleSnapshot:
    return RuleSnapshot(
        run_id=UUID(int=3),
        retailer_id=UUID(int=4),
        run_date=date(2026, 12, 12),
        kind=kind,
        scope_hash="b" * 64,
        context_key="default",
        offer_policy_version=1,
        hash_schema_version=1,
        baseline_run_id=baseline_run_id,
        products=products,
        member_ids=(
            member_ids
            if member_ids is not None
            else frozenset(product.product_id for product in products)
        ),
        categories=categories,
        task_counts={("category", "done"): len(categories)},
        baseline_products=baseline_products,
        baseline_member_ids=baseline_member_ids,
        baseline_error=None,
    )


def test_baseline_checks_are_explicitly_not_applicable_on_first_run() -> None:
    results = {result.name: result for result in evaluate_rules(_snapshot())}

    for name in ("fill_rate_drift", "baseline_integrity", "volume_drift", "change_sanity"):
        assert results[name].status == "passed"
        assert results[name].details["applicability"] == "not_applicable"
        assert results[name].details["reason"] == "no_comparable_baseline"


def test_product_failures_affect_observation_coverage_not_discovery_completion() -> None:
    category = _category(
        fetch_failed=1,
        persisted=9,
        discovered=10,
        advertised_total=10,
    )
    results = {result.name: result for result in evaluate_rules(_snapshot(categories=(category,)))}

    assert results["discovery_complete"].status == "passed"
    assert results["observation_coverage"].status == "failed"
    assert results["observation_coverage"].metric == Decimal("90.00")


def test_price_display_mismatch_blocks_without_a_baseline() -> None:
    products = (
        _product(),
        _product(product_id=UUID(int=9), retailer_product_id="999", price_display_mismatch=True),
    )

    result = {item.name: item for item in evaluate_rules(_snapshot(products=products))}[
        "price_display"
    ]

    assert result.blocking is True
    assert result.status == "failed"
    assert result.metric == Decimal("50.00")
    assert result.details["mismatched_product_ids"] == ["999"]


def test_plausibility_counts_anomalous_products_once_and_remains_advisory() -> None:
    product = _product(
        price=Decimal(0),
        was_price=Decimal(0),
        name="<b></b>",
    )
    result = {
        item.name: item
        for item in evaluate_rules(
            _snapshot(products=(product,)),
            RuleThresholds(max_price_anomaly_pct=Decimal(0)),
        )
    }["plausibility"]

    assert result.status == "warning"
    assert result.blocking is False
    assert result.metric == Decimal("100.00")
    assert result.details["anomalous_products"] == 1
    assert result.details["anomalies"]["price_out_of_range"] == 1  # type: ignore[index]
    assert result.details["anomalies"]["was_price_not_above_price"] == 1  # type: ignore[index]
    assert result.details["anomalies"]["invalid_name"] == 1  # type: ignore[index]


def test_brand_change_does_not_affect_baseline_fill_drift() -> None:
    current = _product(brand=None, product_id=UUID(int=1))
    baseline_product = _product(brand="Brand", product_id=UUID(int=1))
    result = {
        item.name: item
        for item in evaluate_rules(
            _snapshot(
                products=(current,),
                baseline_run_id=UUID(int=5),
                baseline_products={UUID(int=1): baseline_product},
                baseline_member_ids=frozenset({UUID(int=1)}),
            )
        )
    }["fill_rate_drift"]

    assert result.status == "passed"
    assert result.metric == Decimal("0.00")
    assert result.threshold == RuleThresholds().max_fill_drift_pp


def test_missing_brand_is_not_a_blocking_field_fill_requirement() -> None:
    results = {
        result.name: result
        for result in evaluate_rules(_snapshot(products=(_product(brand=None),)))
    }

    assert results["field_fill"].status == "passed"
    assert results["field_fill"].blocking is True
    assert "brand" not in results["field_fill"].details["fill_pct"]  # type: ignore[operator]


def test_confirmed_sold_out_product_is_complete_without_price_or_seller() -> None:
    product = _product(
        price=None,
        currency=None,
        seller_name=None,
        seller_type="unknown",
        is_available=False,
        offers=({"availability": "out_of_stock"},),
    )

    results = {result.name: result for result in evaluate_rules(_snapshot(products=(product,)))}

    assert results["completeness"].status == "passed"
    assert results["completeness"].details["complete_products"] == 1


def test_unavailable_without_confirmed_sold_out_offer_is_incomplete() -> None:
    product = _product(
        price=None,
        currency=None,
        seller_name=None,
        seller_type="unknown",
        is_available=False,
        offers=({"availability": "unknown"},),
    )

    result = {item.name: item for item in evaluate_rules(_snapshot(products=(product,)))}[
        "completeness"
    ]

    assert result.status == "failed"


def test_thresholds_reject_invalid_percentage_ranges() -> None:
    with pytest.raises(ValueError, match="between 0 and 100"):
        RuleThresholds(max_invalid_type_pct=Decimal("101"))


def test_type_format_rejects_invalid_gtin_and_product_host() -> None:
    product = _product(ean="1234567890123", product_url="https://example.com/product/1")
    result = {
        item.name: item
        for item in evaluate_rules(
            _snapshot(products=(product,)),
            RuleThresholds(max_invalid_type_pct=Decimal(0)),
        )
    }["type_format"]

    assert result.status == "failed"
    assert result.details["invalid_products"] == 1


def test_offer_uniqueness_detects_repeated_offer_keys() -> None:
    product = _product(offers=({"offer_key": "delivery|bq"}, {"offer_key": "delivery|bq"}))
    result = {item.name: item for item in evaluate_rules(_snapshot(products=(product,)))}[
        "offer_uniqueness"
    ]

    assert result.status == "failed"
    assert result.metric == Decimal(1)


def test_discovery_rules_distinguish_incomplete_and_out_of_range_categories() -> None:
    category = _category(
        discovery_complete=False,
        stop_reason="terminal_signal_missing",
        discovered=80,
        advertised_total=100,
    )
    results = {item.name: item for item in evaluate_rules(_snapshot(categories=(category,)))}

    assert results["discovery_complete"].status == "failed"
    assert results["discovery_reconciliation"].status == "failed"
    assert results["discovery_reconciliation"].details["out_of_range_categories"] == [category.url]


def test_incompatible_baseline_errors_block_dependent_checks() -> None:
    snapshot = replace(
        _snapshot(baseline_run_id=UUID(int=5)),
        baseline_error="baseline_run_incompatible",
    )
    results = {item.name: item for item in evaluate_rules(snapshot)}

    assert results["baseline_integrity"].status == "error"
    assert results["fill_rate_drift"].status == "error"
    assert results["volume_drift"].status == "error"
    assert results["change_sanity"].status == "warning"
    assert results["change_sanity"].blocking is False


def test_volume_drift_uses_unique_category_membership() -> None:
    snapshot = _snapshot(
        baseline_run_id=UUID(int=5),
        baseline_products={},
        baseline_member_ids=frozenset(UUID(int=value) for value in range(1, 11)),
        member_ids=frozenset(UUID(int=value) for value in range(1, 6)),
    )
    result = {item.name: item for item in evaluate_rules(snapshot)}["volume_drift"]

    assert result.status == "failed"
    assert result.metric == Decimal(50)


def test_promotion_quality_and_scraper_health_are_advisory() -> None:
    product = _product(
        promo_state="shown",
        promo_label="Save",
        was_price=None,
        field_sources={"name": "css"},
    )
    results = {
        item.name: item
        for item in evaluate_rules(
            _snapshot(products=(product,)),
            RuleThresholds(max_fallback_warning_pct=Decimal(0)),
        )
    }

    assert results["promotion_quality"].status == "warning"
    assert results["promotion_quality"].blocking is False
    assert results["scraper_health"].status == "warning"
    assert results["scraper_health"].blocking is False


def test_change_sanity_and_canary_integrity_report_expected_states() -> None:
    current = _product(price=Decimal("20.00"))
    baseline = _product(price=Decimal("10.00"))
    snapshot = _snapshot(
        products=(current,),
        baseline_run_id=UUID(int=5),
        baseline_products={current.product_id: baseline},
        baseline_member_ids=frozenset({current.product_id}),
        kind="canary",
    )
    results = {
        item.name: item
        for item in evaluate_rules(
            replace(snapshot, products=(replace(current, content_hash=None),)),
            RuleThresholds(max_price_change_warning_pct=Decimal(0)),
        )
    }

    assert results["change_sanity"].status == "warning"
    assert results["change_sanity"].blocking is False
    assert results["canary_integrity"].status == "failed"
