from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from pydantic import BaseModel

from bqscraper.health.llm import (
    AuditConfig,
    AuditProduct,
    Evidence,
    InvalidLlmResponseError,
    LlmAuditError,
    LlmBatchOutput,
    LlmClientError,
    LlmFinding,
    LlmSummaryFinding,
    LlmSummaryOutput,
    TitleSuggestions,
    _finding_status,
    _load_audit_products,
    _request,
    _RequestFailure,
    _Response,
    _summary_finding_status,
    _summary_stats,
    _validate_batch_response,
    _validate_evidence,
    _validate_summary_response,
    build_batches,
    select_sample,
)


@dataclass(frozen=True)
class _UsageValue:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class _ResponseValue:
    output_parsed: BaseModel | None
    output: tuple[object, ...]
    id: str | None
    usage: _UsageValue | None


def _product(
    index: int,
    *,
    categories: tuple[str, ...] = ("tools",),
    is_new: bool = False,
    major_price_change: bool = False,
    rule_warning: bool = False,
    price: str = "10.00",
) -> AuditProduct:
    return AuditProduct(
        product_id=f"product-{index}",
        categories=categories,
        fields={
            "name": f"Product {index}",
            "category_path": list(categories),
            "price": price,
            "listing_brand": None,
        },
        is_new=is_new,
        major_price_change=major_price_change,
        rule_warning=rule_warning,
    )


def _response(parsed: BaseModel) -> _Response:
    return _ResponseValue(output_parsed=parsed, output=(), id="request-1", usage=None)


def _finding(product_id: str, *, quote: str = "10.00") -> LlmFinding:
    return LlmFinding(
        product_id=product_id,
        verdict="suspect",
        issue_type="unexpected_price",
        field="price",
        explanation="Price may be inconsistent.",
        evidence=[Evidence(field="price", quote=quote)],
        confidence=0.8,
        title_suggestions=TitleSuggestions(),
    )


def test_title_suggestions_require_whole_spans_from_the_same_title() -> None:
    suggestions = TitleSuggestions(
        brand="Acme",
        model_number="X1",
        size="2.5 cm",
        pack_quantity="Pack of 4",
    )
    accepted, rejected = suggestions.grounded("Acme X100 spacers, 25 mm (Pack of 4)")

    assert accepted == {"brand": "Acme", "pack_quantity": "Pack of 4"}
    assert rejected == {
        "model_number": {"value": "X1", "reason": "not_verbatim_title_span"},
        "size": {"value": "2.5 cm", "reason": "not_verbatim_title_span"},
    }


def test_title_suggestion_case_mismatch_exports_the_titles_own_text() -> None:
    accepted, rejected = TitleSuggestions(brand="Kenable", model_number="X100").grounded(
        "kenable X1000 CCTV lead, 15m"
    )

    assert accepted == {"brand": "kenable"}
    assert rejected == {"model_number": {"value": "X100", "reason": "not_verbatim_title_span"}}


@pytest.mark.parametrize(
    ("title", "suggestions", "accepted", "reasons"),
    [
        (
            "Acme 1080p camera, 10-Year sensor",
            TitleSuggestions(size="10-Year"),
            {},
            {"size": "size_without_unit"},
        ),
        ("Acme 1080p camera", TitleSuggestions(size="1080p"), {}, {"size": "size_without_unit"}),
        ("Acme 16 in 1 scale", TitleSuggestions(size="16 in 1"), {}, {"size": "size_without_unit"}),
        (
            "Alarm Kit with 2 smoke alarms",
            TitleSuggestions(pack_quantity="Kit"),
            {},
            {"pack_quantity": "pack_without_count"},
        ),
        (
            "50m (164 ft) cable, Twin Pack",
            TitleSuggestions(size="50m (164 ft)", pack_quantity="Twin Pack"),
            {"size": "50m (164 ft)", "pack_quantity": "Twin Pack"},
            {},
        ),
        (
            "5.5 x 2.1mm DC plug",
            TitleSuggestions(size="5.5 x 2.1mm"),
            {"size": "5.5 x 2.1mm"},
            {},
        ),
    ],
)
def test_size_needs_a_unit_and_pack_quantity_needs_a_count(
    title: str,
    suggestions: TitleSuggestions,
    accepted: dict[str, str],
    reasons: dict[str, str],
) -> None:
    got_accepted, got_rejected = suggestions.grounded(title)

    assert got_accepted == accepted
    assert {field: item["reason"] for field, item in got_rejected.items()} == reasons


def test_missing_title_cannot_substantiate_a_suggestion() -> None:
    assert TitleSuggestions(brand="Acme").grounded(None) == (
        {},
        {"brand": {"value": "Acme", "reason": "not_verbatim_title_span"}},
    )
    assert TitleSuggestions().grounded("Generic spacers") == ({}, {})


def test_sample_prioritizes_new_then_changed_then_rule_warning() -> None:
    products = (
        _product(1),
        _product(2, rule_warning=True),
        _product(3, major_price_change=True),
        _product(4, is_new=True),
    )

    sample = select_sample(products, limit=3, seed=2)

    assert [product.product_id for product in sample] == ["product-4", "product-3", "product-2"]


def test_sample_is_deterministic_category_balanced_and_unique() -> None:
    products = (
        _product(1, categories=("a", "b")),
        _product(2, categories=("a",)),
        _product(3, categories=("a",)),
        _product(4, categories=("b",)),
        _product(5, categories=("b",)),
    )

    first = select_sample(products, limit=4, seed=17)
    second = select_sample(products, limit=4, seed=17)

    assert first == second
    assert len({product.product_id for product in first}) == 4
    assert {category for product in first for category in product.categories} == {"a", "b"}


def test_rule_warning_ids_match_retailer_product_ids() -> None:
    class _Cursor:
        def __init__(self, rows: tuple[tuple[object, ...], ...]) -> None:
            self.rows = rows

        def fetchall(self) -> tuple[tuple[object, ...], ...]:
            return self.rows

    class _Connection:
        def execute(self, query: str, params: object) -> _Cursor:
            if "SELECT details" in query:
                return _Cursor((({"anomalous_product_ids": ["SKU-123"]},),))
            return _Cursor(
                (
                    (
                        UUID(int=1),
                        "Widget",
                        "Brand",
                        ["Tools"],
                        Decimal("10.00"),
                        "GBP",
                        None,
                        "no_promo",
                        True,
                        None,
                        ["category-1"],
                        None,
                        "SKU-123",
                    ),
                )
            )

    products = _load_audit_products(
        _Connection(),  # type: ignore[arg-type]
        run_id=UUID(int=2),
        retailer_id=UUID(int=3),
        run_date=date(2026, 12, 12),
        baseline_run_id=None,
        gate_execution_id=UUID(int=4),
    )

    assert len(products) == 1
    assert products[0].rule_warning is True


def test_batches_enforce_record_count_and_serialized_input_caps() -> None:
    products = tuple(_product(index) for index in range(5))

    batches = build_batches(
        products,
        batch_size=2,
        max_batches=3,
        max_input_chars=2_000,
    )

    assert [len(batch) for batch in batches] == [2, 2, 1]

    with pytest.raises(ValueError, match="limits must be positive"):
        build_batches(products, batch_size=0, max_batches=1, max_input_chars=2_000)
    with pytest.raises(LlmAuditError, match="exceeds the per-request input cap"):
        build_batches(
            (_product(6, price="1" * 1_100),),
            batch_size=1,
            max_batches=1,
            max_input_chars=1_000,
        )


def test_config_rejects_non_finite_timeouts() -> None:
    with pytest.raises(ValueError, match="timeouts must be positive"):
        AuditConfig(request_timeout_seconds=float("nan"))


def test_product_response_requires_exact_ids_and_supplied_evidence() -> None:
    batch = (_product(1), _product(2))
    valid = _response(LlmBatchOutput(findings=[_finding("product-1"), _finding("product-2")]))

    assert len(_validate_batch_response(valid, batch)) == 2

    unknown = _response(LlmBatchOutput(findings=[_finding("product-1"), _finding("unknown")]))
    with pytest.raises(InvalidLlmResponseError, match="unknown_product_ids"):
        _validate_batch_response(unknown, batch)

    missing = _response(LlmBatchOutput(findings=[_finding("product-1")]))
    with pytest.raises(InvalidLlmResponseError, match="incomplete_findings"):
        _validate_batch_response(missing, batch)

    duplicate = _response(LlmBatchOutput(findings=[_finding("product-1"), _finding("product-1")]))
    with pytest.raises(InvalidLlmResponseError, match="duplicate_product_ids"):
        _validate_batch_response(duplicate, batch)

    invented_quote = _response(
        LlmBatchOutput(
            findings=[
                _finding("product-1", quote="999"),
                _finding("product-2"),
            ]
        )
    )
    with pytest.raises(InvalidLlmResponseError, match="evidence_quote_not_in_supplied_field"):
        _validate_batch_response(invented_quote, batch)


def test_evidence_tolerates_rendering_differences_but_not_added_text() -> None:
    fields = _product(1, categories=("Power Tools", "Drills")).fields

    _validate_evidence(
        [
            Evidence(field="price", quote='"10.00"'),
            Evidence(field="name", quote="Product  1"),
            Evidence(field="category_path", quote='["Power Tools","Drills"]'),
            Evidence(field="category_path", quote="Power Tools / Drills"),
            Evidence(field="listing_brand", quote="null"),
        ],
        fields,
    )

    with pytest.raises(
        InvalidLlmResponseError, match="evidence_quote_not_in_supplied_field:listing_brand"
    ):
        _validate_evidence([Evidence(field="listing_brand", quote="Acme")], fields)
    with pytest.raises(InvalidLlmResponseError, match="evidence_quote_not_in_supplied_field:price"):
        _validate_evidence([Evidence(field="price", quote="£10.00")], fields)
    with pytest.raises(InvalidLlmResponseError, match="evidence_quote_not_in_supplied_field"):
        _validate_evidence([Evidence(field="price", quote='""')], fields)


def test_suspicious_product_and_summary_findings_need_evidence() -> None:
    product = _response(
        LlmBatchOutput(
            findings=[
                LlmFinding(
                    product_id="product-1",
                    verdict="suspect",
                    explanation="Potential issue.",
                    evidence=[],
                    confidence=0.5,
                    title_suggestions=TitleSuggestions(),
                )
            ]
        )
    )
    with pytest.raises(InvalidLlmResponseError, match="requires_evidence"):
        _validate_batch_response(product, (_product(1),))

    summary = _response(
        LlmSummaryOutput(
            findings=[
                LlmSummaryFinding(
                    verdict="suspect",
                    issue_type="fill_rate_drop",
                    explanation="Brand coverage changed.",
                    evidence=[Evidence(field="brand_fill_pct", quote="50.00")],
                    confidence=0.7,
                )
            ]
        )
    )
    _validate_summary_response(
        summary,
        {
            "product_count": 2,
            "brand_fill_pct": "50.00",
            "price_distribution_by_category": {"tools": {"min": "1", "max": "2"}},
        },
    )


def test_summary_statistics_use_exact_decimal_medians_and_ignore_invalid_prices() -> None:
    products = (
        _product(1, categories=("tools",), price="1"),
        _product(2, categories=("tools",), price="2"),
        _product(3, categories=("tools",), price="3"),
        _product(4, categories=("garden",), price="invalid"),
    )

    summary = _summary_stats(products)

    assert summary["product_count"] == 4
    assert summary["price_min"] == "1"
    assert summary["price_median"] == "2"
    assert summary["price_max"] == "3"
    assert summary["price_distribution_by_category"] == {
        "tools": {"min": "1", "median": "2", "max": "3"}
    }
    assert summary["baseline_available"] is False


def test_audit_prompts_do_not_call_expected_discounts_or_first_run_new_items_suspicious() -> None:
    from bqscraper.health.llm import _SUMMARY_SYSTEM_PROMPT, _SYSTEM_PROMPT

    assert "was-price above the current price is normal" in _SYSTEM_PROMPT
    assert "lower current price than previous_price" in _SYSTEM_PROMPT
    assert "baseline_available is false" in _SUMMARY_SYSTEM_PROMPT


def _discount_product(
    *,
    price: str = "7.99",
    was_price: str = "8.99",
    promo_state: str = "shown",
    rule_warning: bool = False,
) -> AuditProduct:
    return AuditProduct(
        product_id="product-1",
        categories=("flooring",),
        fields={
            "name": "Gripper rods",
            "price": price,
            "currency": "GBP",
            "was_price": was_price,
            "promo_state": promo_state,
        },
        is_new=True,
        major_price_change=False,
        rule_warning=rule_warning,
    )


@pytest.mark.parametrize(
    ("product", "cited", "expected"),
    [
        (_discount_product(), ("was_price",), ("passed", "rule_validated_discount")),
        (
            _discount_product(price="21.00", was_price="59.99"),
            ("was_price", "price"),
            ("passed", "rule_validated_discount"),
        ),
        (_discount_product(price="5.00", was_price="100.00"), ("was_price",), ("warning", None)),
        (_discount_product(price="8.99", was_price="8.99"), ("was_price",), ("warning", None)),
        (_discount_product(promo_state="unknown"), ("was_price",), ("warning", None)),
        (_discount_product(rule_warning=True), ("was_price",), ("warning", None)),
        (_discount_product(), ("was_price", "name"), ("warning", None)),
        (_discount_product(), ("price",), ("warning", None)),
    ],
    ids=[
        "small-valid-discount",
        "large-valid-discount",
        "discount-above-rule-maximum",
        "was-price-not-above-price",
        "promotion-not-shown",
        "rule-layer-flagged-product",
        "cites-a-non-price-field",
        "does-not-concern-was-price",
    ],
)
def test_discount_suspicion_is_passed_only_when_rules_already_validate_it(
    product: AuditProduct,
    cited: tuple[str, ...],
    expected: tuple[str, str | None],
) -> None:
    finding = LlmFinding(
        product_id=product.product_id,
        verdict="suspect",
        issue_type="price inconsistency",
        field=cited[0],
        explanation="Significant discount needs verification.",
        evidence=[Evidence(field=field, quote=str(product.fields[field])) for field in cited],
        confidence=0.7,
        title_suggestions=TitleSuggestions(),
    )

    assert _finding_status(finding, product) == expected


@pytest.mark.parametrize(
    ("verdict", "field", "baseline_available", "expected"),
    [
        ("ok", "brand_fill_pct", False, ("passed", None)),
        ("suspect", "brand_fill_pct", False, ("warning", None)),
        ("suspect", "new_product_count", False, ("passed", "first_run_all_products_new")),
        ("suspect", "new_product_count", True, ("warning", None)),
    ],
    ids=["ok-is-passed", "suspect-is-warning", "first-run-new-count", "new-count-with-baseline"],
)
def test_summary_finding_status_follows_verdict_and_first_run_context(
    verdict: str,
    field: str,
    baseline_available: bool,
    expected: tuple[str, str | None],
) -> None:
    summary = {"baseline_available": baseline_available, "new_product_count": 205}
    finding = LlmSummaryFinding.model_validate(
        {
            "verdict": verdict,
            "issue_type": "observation",
            "explanation": "Aggregate observation.",
            "evidence": [{"field": field, "quote": "205"}],
            "confidence": 0.8,
        }
    )

    assert _summary_finding_status(finding, summary) == expected


def test_client_error_reason_is_safe_and_refusal_is_explicit() -> None:
    error = LlmClientError("api_key=secret-value")
    refusal = LlmClientError("provider refused", refused=True)

    assert error.reason_code == "provider_request_failed"
    assert _RequestFailure("error", error.reason_code).reason == "provider_request_failed"
    assert refusal.refused is True
    assert refusal.reason_code == "provider_request_failed"


@pytest.mark.parametrize(
    ("exception", "expected_status", "expected_reason"),
    [
        (TimeoutError(), "incomplete", "request_timeout"),
        (LlmClientError("provider_timeout"), "incomplete", "provider_timeout"),
        (LlmClientError("provider refused", refused=True), "refused", "provider_refusal"),
    ],
)
def test_request_failures_preserve_timeout_and_refusal_states(
    exception: Exception,
    expected_status: str,
    expected_reason: str,
) -> None:
    class _Responses:
        def parse(self, **kwargs: object) -> None:
            raise exception

    failure = _request(
        type("Client", (), {"responses": _Responses()})(),
        model="test-model",
        input_text="{}",
        output_type=LlmBatchOutput,
        config=AuditConfig(),
        deadline=time.monotonic() + 10,
    )

    assert isinstance(failure, _RequestFailure)
    assert failure.status == expected_status
    assert failure.reason == expected_reason


def test_oversized_summary_is_rejected_before_provider_request() -> None:
    class _Responses:
        called = False

        def parse(self, **kwargs: object) -> _Response:
            self.called = True
            raise AssertionError("oversized input reached the provider")

    responses = _Responses()
    failure = _request(
        type("Client", (), {"responses": responses})(),
        model="test-model",
        input_text="x" * 1_001,
        output_type=LlmSummaryOutput,
        config=AuditConfig(max_input_chars=1_000),
        deadline=time.monotonic() + 10,
    )

    assert isinstance(failure, _RequestFailure)
    assert failure.status == "error"
    assert failure.reason == "request_input_exceeds_limit"
    assert responses.called is False
