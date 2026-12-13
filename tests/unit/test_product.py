"""Contract tests for the assembled product-page parser."""

import re
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from fixture_loader import fixture_meta, load_fixture

from bqscraper.models import Availability, FieldSource, PromoState, SellerType
from bqscraper.parse.product import ProductParseError, parse_product

OBSERVED_AT = datetime(2026, 12, 12, 17, 30, tzinfo=UTC)
FIRST_PARTY_NAME = (
    "GoodHome Dizel Brushed Grey Nickel effect Straight Lever on rose Door handle, Pair"
)


def _url(fixture: str) -> str:
    return str(fixture_meta(fixture)["url"])


def _without_scripts(page: bytes) -> bytes:
    return re.sub(rb"<script\b[^>]*>.*?</script\s*>", b"", page, flags=re.IGNORECASE | re.DOTALL)


def _issue_pairs(record: object) -> set[tuple[str, str]]:
    return {
        (issue.field, issue.code)
        for issue in record.issues  # type: ignore[attr-defined]
    }


def test_assembles_identity_content_offers_and_source_metadata() -> None:
    record = parse_product(
        load_fixture("pdp_live_first_party"),
        _url("pdp_live_first_party"),
        OBSERVED_AT,
    )

    assert record.retailer_product_id == "5063022836243"
    assert record.name == FIRST_PARTY_NAME
    assert record.brand == "GoodHome"
    assert record.ean == "5063022836243"
    assert record.category_path == ("Home", "Hardware", "Handles & knobs", "Handles")
    assert record.image_url is not None
    assert record.image_url.startswith("https://media.diy.com/")
    assert record.attributes["Handle length"] == "121.5mm"
    assert record.attributes["material"] == "Aluminium & zamak"

    assert len(record.offers) == 3
    assert {offer.seller_name for offer in record.offers} == {"B&Q"}
    assert {offer.price for offer in record.offers} == {Decimal("17")}
    assert {offer.currency for offer in record.offers} == {"GBP"}
    assert {offer.availability for offer in record.offers} == {Availability.in_stock}

    assert record.field_sources["name"] == FieldSource.jsonld
    assert record.field_sources["brand"] == FieldSource.jsonld
    assert record.field_sources["ean"] == FieldSource.jsonld
    assert record.field_sources["category_path"] == FieldSource.jsonld
    assert record.field_sources["image_url"] == FieldSource.jsonld
    assert record.field_sources["attributes"] == FieldSource.jsonld
    assert record.field_sources["price"] == FieldSource.jsonld
    assert record.price == Decimal("17")
    assert record.currency == "GBP"
    assert record.is_available is True
    assert record.seller_type == SellerType.first_party
    assert record.promo_state == PromoState.shown
    assert record.promo_label == "New"


def test_structured_price_that_differs_from_displayed_price_is_flagged() -> None:
    page = load_fixture("pdp_live_first_party")
    assert ("price", "price_display_mismatch") not in _issue_pairs(
        parse_product(page, _url("pdp_live_first_party"), OBSERVED_AT)
    )
    displayed_elsewhere, count = re.subn(
        rb"(<[^>]*data-testid=\"product-price\"[^>]*>).*?(</span\s*>)",
        rb"\g<1>&#163;99.00\g<2>",
        page,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert count == 1

    record = parse_product(displayed_elsewhere, _url("pdp_live_first_party"), OBSERVED_AT)

    assert record.price == Decimal("17")
    assert ("price", "price_display_mismatch") in _issue_pairs(record)


def test_product_id_prefers_request_url_then_falls_back_to_jsonld_url() -> None:
    page = load_fixture("pdp_live_id_not_gtin")

    request_url_id = parse_product(
        page,
        "https://www.diy.com/departments/item/999999_BQ.prd",
        OBSERVED_AT,
    )
    jsonld_url_id = parse_product(
        page,
        "https://www.diy.com/departments/item",
        OBSERVED_AT,
    )

    assert request_url_id.retailer_product_id == "999999"
    assert jsonld_url_id.retailer_product_id == "1725375"
    assert jsonld_url_id.ean == "3663602992271"


def test_css_fallback_uses_product_name_and_price_and_reports_missing_data() -> None:
    page = _without_scripts(load_fixture("pdp_live_first_party"))
    record = parse_product(page, _url("pdp_live_first_party"), OBSERVED_AT)

    assert record.name == FIRST_PARTY_NAME
    assert record.price == Decimal("17")
    assert record.currency == "GBP"
    assert record.field_sources["name"] == FieldSource.css
    assert record.field_sources["price"] == FieldSource.css
    issues = _issue_pairs(record)
    assert ("jsonld", "missing") in issues
    assert ("brand", "missing_field") in issues

    # Other headings and price-like text in the same fixture must not become fallbacks.
    without_target_elements = re.sub(
        rb"<h1\b(?=[^>]*data-testid=\"product-name\")[^>]*>.*?</h1\s*>",
        b"",
        page,
        flags=re.IGNORECASE | re.DOTALL,
    )
    without_target_elements = re.sub(
        rb"<[^>]*data-testid=\"product-price\"[^>]*>.*?</span\s*>",
        b"",
        without_target_elements,
        flags=re.IGNORECASE | re.DOTALL,
    )
    no_css_values = parse_product(
        without_target_elements,
        _url("pdp_live_first_party"),
        OBSERVED_AT,
    )
    assert no_css_values.name is None
    assert no_css_values.price is None


def test_first_party_hydration_supplies_current_was_price_and_promotion() -> None:
    page = load_fixture("pdp_live_first_party_was_price")
    without_jsonld_price = page.replace(
        b'"price":"6","priceCurrency":"GBP",',
        b'"priceCurrency":"GBP",',
        1,
    )
    assert without_jsonld_price != page
    record = parse_product(
        without_jsonld_price,
        _url("pdp_live_first_party_was_price"),
        OBSERVED_AT,
    )

    assert record.price == Decimal("6")
    assert record.was_price == Decimal("8.74")
    assert record.currency == "GBP"
    assert record.is_available is False
    assert record.promo_state == PromoState.shown
    assert record.promo_label == "Clearance"
    assert record.field_sources["price"] == FieldSource.hydration
    assert record.field_sources["was_price"] == FieldSource.hydration
    assert record.offers[0].price == Decimal("6")
    assert record.offers[0].was_price == Decimal("8.74")


def test_scoped_css_fallback_can_capture_a_visible_was_price() -> None:
    page = _without_scripts(load_fixture("pdp_live_first_party_was_price"))

    record = parse_product(page, _url("pdp_live_first_party_was_price"), OBSERVED_AT)

    assert record.price == Decimal("6")
    assert record.was_price == Decimal("8.74")
    assert record.field_sources["price"] == FieldSource.css
    assert record.field_sources["was_price"] == FieldSource.css
    assert record.promo_state == PromoState.shown


def test_malformed_hydration_is_reported_without_discarding_jsonld_product() -> None:
    page = load_fixture("pdp_live_first_party")
    malformed = re.sub(
        rb'(streamController\.enqueue\()"(?:(?:\\.)|[^"\\])*"',
        rb'\1"not-json"',
        page,
        count=1,
    )
    assert malformed != page

    record = parse_product(malformed, _url("pdp_live_first_party"), OBSERVED_AT)

    assert record.retailer_product_id == "5063022836243"
    assert record.name is not None
    assert record.price == Decimal("17")
    assert ("hydration", "malformed_hydration") in _issue_pairs(record)


@pytest.mark.parametrize(
    ("replacement", "expected", "source", "expected_issues"),
    [
        (b"", "3663602992271", FieldSource.hydration, set()),
        (b'"gtin14":"03663602992271",', "03663602992271", FieldSource.jsonld, set()),
        (b'"gtin13":"5063022836243",', None, None, {"source_mismatch", "missing_field"}),
    ],
)
def test_barcode_checks_hydration_without_treating_the_retailer_id_as_a_gtin(
    replacement: bytes,
    expected: str | None,
    source: FieldSource | None,
    expected_issues: set[str],
) -> None:
    fixture = "pdp_live_id_not_gtin"
    page = load_fixture(fixture)
    changed = page.replace(b'"gtin13":"3663602992271",', replacement, 1)
    assert changed != page

    record = parse_product(changed, _url(fixture), OBSERVED_AT)

    assert record.retailer_product_id == "1725375"
    assert record.ean == expected
    assert record.field_sources.get("ean") == source
    assert {code for field, code in _issue_pairs(record) if field == "ean"} == expected_issues


@pytest.mark.parametrize(
    ("jsonld_model", "expected_source"),
    [
        (b'"model":"101CP",', FieldSource.jsonld),
        (b"", FieldSource.hydration),
        (b'"model":"101CP-EU",', None),
    ],
)
def test_cross_checks_labelled_model_and_keeps_mpn_separate(
    jsonld_model: bytes, expected_source: FieldSource | None
) -> None:
    fixture = "pdp_live_sold_out"
    page = load_fixture(fixture)
    changed = page.replace(b'"model":"101CP",', jsonld_model + b'"mpn":"101CP-UK",', 1)
    assert changed != page

    record = parse_product(changed, _url(fixture), OBSERVED_AT)

    assert record.attributes.get("model_number") == ("101CP" if expected_source else None)
    assert record.field_sources.get("model_number") == expected_source
    assert (("model_number", "source_mismatch") in _issue_pairs(record)) is (
        expected_source is None
    )
    assert record.attributes["mpn"] == "101CP-UK"
    assert record.field_sources["mpn"] == FieldSource.jsonld


def test_captures_labelled_pack_quantity_without_using_the_title() -> None:
    fixture = "pdp_live_first_party"
    record = parse_product(load_fixture(fixture), _url(fixture), OBSERVED_AT)

    assert "Pair" in (record.name or "")
    assert record.attributes["pack_quantity"] == "1"


def test_flags_a_title_and_was_price_that_disagree_with_page_markup() -> None:
    fixture = "pdp_live_first_party_was_price"
    page = load_fixture(fixture)
    changed, count = re.subn(
        rb'(<span\b[^>]*data-testid="was-price"[^>]*>).*?(</span>)',
        rb"\g<1>Was 9.99\g<2>",
        page,
        flags=re.DOTALL,
    )
    assert count == 1
    changed, count = re.subn(
        rb'(<h1\b[^>]*data-testid="product-name"[^>]*>).*?(</h1>)',
        rb"\g<1>Different title\g<2>",
        changed,
        flags=re.DOTALL,
    )
    assert count == 1

    record = parse_product(changed, _url(fixture), OBSERVED_AT)

    assert record.name != "Different title"
    assert record.was_price == Decimal("8.74")
    assert {field for field, code in _issue_pairs(record) if code == "source_mismatch"} == {
        "name",
        "was_price",
    }


@pytest.mark.parametrize(
    "fixture",
    [
        "pdp_aggregateoffer_synthetic",
        "pdp_discounted",
        "pdp_first_party",
        "pdp_marketplace",
        "pdp_live_aggregateoffer_multi_seller",
        "pdp_live_basket_promotion",
        "pdp_live_first_party",
        "pdp_live_first_party_was_price",
        "pdp_live_id_not_gtin",
        "pdp_live_invalid_gtin",
        "pdp_live_mp_discount_active",
        "pdp_live_mp_discount_expired",
        "pdp_live_mp_was_price",
        "pdp_live_sold_out",
    ],
)
def test_all_saved_product_pages_assemble(fixture: str) -> None:
    record = parse_product(load_fixture(fixture), _url(fixture), OBSERVED_AT)

    assert record.retailer_product_id
    assert record.url == _url(fixture)
    assert record.name is not None
    assert record.field_sources["name"] in {FieldSource.jsonld, FieldSource.css}


def test_missing_product_id_raises_parse_error() -> None:
    with pytest.raises(ProductParseError):
        parse_product(
            "<html><body></body></html>",
            "https://www.diy.com/departments/item",
            OBSERVED_AT,
        )


def test_invalid_source_barcode_is_retained_as_an_issue_not_a_clean_ean() -> None:
    record = parse_product(
        load_fixture("pdp_live_invalid_gtin"),
        _url("pdp_live_invalid_gtin"),
        OBSERVED_AT,
    )

    assert record.ean is None
    assert "ean" not in record.field_sources
    issue = next(issue for issue in record.issues if issue.code == "invalid_ean")
    assert "5056600310621" in issue.detail
