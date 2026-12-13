from decimal import Decimal

import pytest
from fixture_loader import load_fixture

from bqscraper.parse.jsonld import extract_jsonld

PRODUCT = '{"@context":"https://schema.org","@type":"Product","name":"%s","offers":%s}'
OFFER = (
    '{"@type":"Offer","price":"%s","priceCurrency":"GBP","description":"Home Delivery",'
    '"availability":"https://schema.org/InStock","seller":{"@type":"Organization","name":"S"}}'
)


def _page(*blocks: str) -> str:
    scripts = "".join(f'<script type="application/ld+json">{b}</script>' for b in blocks)
    return f"<html><head>{scripts}</head><body></body></html>"


def _codes(page: object) -> set[str]:
    return {issue.code for issue in page.issues}  # type: ignore[attr-defined]


# ---------------------------------------------------------------- live fixtures


def test_offer_list_is_seller_by_channel() -> None:
    page = extract_jsonld(load_fixture("pdp_live_mp_discount_expired"))
    product = page.product
    assert product is not None
    assert product.offer_shape == "list"
    assert {o.channel_raw for o in product.offers} == {
        "Click and Collect",
        "In-Store Purchase",
        "Home Delivery",
    }
    assert {o.seller_name for o in product.offers} == {"Grandeco UK Limited"}
    assert all(o.price == Decimal("32") and o.currency == "GBP" for o in product.offers)
    assert page.issues == ()


def test_aggregate_offer_is_flattened_and_low_price_never_surfaces() -> None:
    product = extract_jsonld(load_fixture("pdp_live_aggregateoffer_multi_seller")).product
    assert product is not None
    assert product.offer_shape == "aggregate"
    assert len(product.offers) == 12
    assert len({o.seller_name for o in product.offers}) == 4
    cheapest = [o for o in product.offers if o.price == Decimal("12.85")]
    assert len({o.seller_name for o in cheapest}) == 1
    assert not hasattr(product, "low_price")


def test_sold_out_single_offer_has_no_price_or_seller() -> None:
    product = extract_jsonld(load_fixture("pdp_live_sold_out")).product
    assert product is not None
    assert product.offer_shape == "offer"
    (offer,) = product.offers
    assert offer.price is None
    assert offer.seller_name is None
    assert offer.availability_raw == "https://schema.org/SoldOut"


def test_identity_fields() -> None:
    product = extract_jsonld(load_fixture("pdp_live_id_not_gtin")).product
    assert product is not None
    assert product.gtin == "3663602992271"
    assert product.url is not None and product.url.endswith("/1725375_BQ.prd")
    assert product.name
    assert product.image_urls and product.image_urls[0].startswith("https://")


def test_invalid_gtin_is_kept_as_is() -> None:
    product = extract_jsonld(load_fixture("pdp_live_invalid_gtin")).product
    assert product is not None
    assert product.gtin == "5056600310621"


def test_html_entities_are_decoded_exactly_once() -> None:
    page = extract_jsonld(load_fixture("pdp_live_mp_discount_expired"))
    assert page.product is not None
    texts = [page.product.name or "", page.product.description or "", *page.breadcrumb]
    texts += list(page.product.image_urls) + list(page.product.attributes.values())
    assert not any("&amp;" in t or "&apos;" in t or "&quot;" in t for t in texts)
    assert any("&" in t for t in page.breadcrumb + page.product.image_urls)


def test_breadcrumb_in_position_order() -> None:
    page = extract_jsonld(load_fixture("pdp_live_mp_discount_expired"))
    assert page.breadcrumb[0] == "Home"
    assert len(page.breadcrumb) >= 3


def test_additional_properties_become_attributes() -> None:
    product = extract_jsonld(load_fixture("pdp_live_invalid_gtin")).product
    assert product is not None
    assert product.attributes
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in product.attributes.items())


@pytest.mark.parametrize(
    "name",
    [
        "pdp_live_mp_discount_active",
        "pdp_live_mp_discount_expired",
        "pdp_live_mp_was_price",
        "pdp_live_first_party",
        "pdp_live_first_party_was_price",
        "pdp_live_aggregateoffer_multi_seller",
        "pdp_live_sold_out",
        "pdp_live_invalid_gtin",
        "pdp_live_id_not_gtin",
        "pdp_live_basket_promotion",
        "pdp_first_party",
        "pdp_marketplace",
        "pdp_discounted",
        "pdp_aggregateoffer_synthetic",
    ],
)
def test_every_product_fixture_extracts(name: str) -> None:
    page = extract_jsonld(load_fixture(name))
    assert page.product is not None, page.issues
    assert page.product.offers


# ---------------------------------------------------------------- edge cases (synthetic)


def test_product_inside_graph_and_list() -> None:
    graph = '{"@context":"https://schema.org","@graph":[%s]}' % (PRODUCT % ("G", f"[{OFFER % 1}]"))
    listed = "[%s]" % (PRODUCT % ("L", f"[{OFFER % 2}]"))
    assert extract_jsonld(_page(graph)).product.name == "G"  # type: ignore[union-attr]
    assert extract_jsonld(_page(listed)).product.name == "L"  # type: ignore[union-attr]


def test_type_given_as_list() -> None:
    block = '{"@type":["Product","Thing"],"name":"T","offers":%s}' % (OFFER % 3)
    assert extract_jsonld(_page(block)).product.name == "T"  # type: ignore[union-attr]


def test_malformed_block_is_an_issue_not_a_crash() -> None:
    page = extract_jsonld(_page("{not json", PRODUCT % ("OK", OFFER % 4)))
    assert page.product is not None and page.product.name == "OK"
    assert "malformed_json" in _codes(page)


def test_no_jsonld_and_no_product() -> None:
    assert "missing" in _codes(extract_jsonld("<html></html>"))
    page = extract_jsonld(_page('{"@type":"WebSite","name":"x"}'))
    assert page.product is None
    assert "product_missing" in _codes(page)


def test_invalid_price_becomes_none_with_issue() -> None:
    page = extract_jsonld(_page(PRODUCT % ("P", OFFER % "£12.99")))
    assert page.product is not None and page.product.offers[0].price is None
    assert "invalid_price" in _codes(page)


def test_numeric_price_is_decimal_not_float() -> None:
    block = PRODUCT % ("N", OFFER.replace('"%s"', "%s") % "12.10")
    price = extract_jsonld(_page(block)).product.offers[0].price  # type: ignore[union-attr]
    assert isinstance(price, Decimal) and price == Decimal("12.10")


def test_entity_double_escaped_is_unescaped_only_once() -> None:
    page = extract_jsonld(_page(PRODUCT % ("A &amp;amp; B", OFFER % 1)))
    assert page.product is not None and page.product.name == "A &amp; B"


def test_offer_extracts_seller_url_and_store_branch_code() -> None:
    block = (
        '{"@type":"Product","name":"Store item","offers":['
        '{"@type":"Offer","seller":{"@type":"Organization","name":"Seller",'
        '"url":"https://seller.example/"},"availableAtOrFrom":{"@type":"Place",'
        '"branchCode":"BR17"},"price":"2.50","priceCurrency":"GBP"}]}'
    )

    product = extract_jsonld(_page(block)).product

    assert product is not None
    assert product.offers[0].seller_id_or_url == "https://seller.example/"
    assert product.offers[0].store_branch_code == "BR17"
