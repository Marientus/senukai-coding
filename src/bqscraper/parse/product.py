"""Assemble page-level extractors into the canonical product record."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from scrapling.parser import Selector

from bqscraper.models import (
    ExtractionIssue,
    FieldSource,
    Offer,
    ProductRecord,
    PromoState,
    SellerType,
)
from bqscraper.parse.jsonld import JsonLdProduct, extract_jsonld
from bqscraper.parse.offers import normalize_offers
from bqscraper.parse.turbostream import TurboStreamError, extract_router_state, pdp_attributes
from bqscraper.urls import product_id_from_url
from bqscraper.values import is_valid_gtin, parse_money

_CSS_AMOUNT = re.compile(r"(?<![\d.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.,])")


class ProductParseError(ValueError):
    """A product page cannot be assembled into a valid product record."""


def parse_product(
    page_html: bytes | str,
    url: str,
    observed_at: datetime,
) -> ProductRecord:
    """Parse a PDP, preserving each field's source and all extraction issues."""
    html_text = (
        page_html.decode("utf-8-sig", errors="replace")
        if isinstance(page_html, bytes)
        else page_html
    )
    issues: list[ExtractionIssue] = []
    if "\ufffd" in html_text:
        issues.append(
            _issue("page_html", "invalid_utf8", "invalid UTF-8 bytes were replaced during decoding")
        )

    jsonld = extract_jsonld(html_text)
    issues.extend(jsonld.issues)
    product = jsonld.product

    attributes: dict[str, Any] | None = None
    try:
        state = extract_router_state(page_html)
    except TurboStreamError as exc:
        issues.append(_issue("hydration", "malformed_hydration", str(exc)))
        state = None
    if state is None:
        issues.append(_issue("hydration", "missing", "no decoded page state"))
    else:
        attributes = pdp_attributes(state)
        if attributes is None:
            issues.append(
                _issue("hydration", "attributes_missing", "PDP attributes were not found")
            )

    normalized = normalize_offers(product, attributes, observed_at) if product is not None else None
    if normalized is not None:
        issues.extend(normalized.issues)

    selector = Selector(page_html)
    field_sources: dict[str, FieldSource] = {}
    name = product.name if product is not None else None
    if name:
        field_sources["name"] = FieldSource.jsonld
    else:
        name = _css_text(selector, '[data-testid="product-name"]', "name", issues)
        if name:
            field_sources["name"] = FieldSource.css

    brand = product.brand if product is not None else None
    if brand:
        field_sources["brand"] = FieldSource.jsonld

    description = product.description if product is not None else None
    if description:
        field_sources["description"] = FieldSource.jsonld

    ean = product.gtin if product is not None else None
    if ean is not None and not is_valid_gtin(ean):
        issues.append(
            _issue("ean", "invalid_ean", f"invalid source EAN/GTIN {ean!r}; clean field left null")
        )
        ean = None
    if ean:
        field_sources["ean"] = FieldSource.jsonld

    category_path = _category_path(product, jsonld.breadcrumb)
    if category_path:
        field_sources["category_path"] = FieldSource.jsonld

    image_url = product.image_urls[0] if product and product.image_urls else None
    if image_url:
        field_sources["image_url"] = FieldSource.jsonld

    product_attributes = product.attributes if product is not None else {}
    if product_attributes:
        field_sources["attributes"] = FieldSource.jsonld

    offers = normalized.offers if normalized is not None else ()
    primary = normalized.primary if normalized is not None else None
    if offers:
        field_sources["offers"] = FieldSource.jsonld

    seller_name = primary.seller_name if primary is not None else None
    if seller_name is None and product is not None:
        seller_name = product.attributes.get("Sold by")
    if seller_name is None and attributes is not None:
        seller_name = _text(attributes.get("sellerName"))
    seller_type = _seller_type(seller_name)
    seller_source = _seller_source(product, attributes, seller_name)
    if seller_name:
        field_sources["seller_name"] = seller_source or FieldSource.hydration
        field_sources["seller_type"] = field_sources["seller_name"]

    price = primary.price if primary is not None else None
    price_source = (
        _primary_price_source(product, primary, attributes)
        if product is not None and primary is not None and price is not None
        else None
    )
    currency = primary.currency if primary is not None and price is not None else None
    if price is None and seller_type == SellerType.first_party:
        price = _hydration_current_price(attributes, issues)
        if price is not None:
            price_source = FieldSource.hydration
            currency = _hydration_currency(attributes) or "GBP"
    if price is None:
        price = _css_price(selector, issues)
        if price is not None:
            price_source = FieldSource.css
            currency = "GBP"
    if price is not None and price_source is not None:
        field_sources["price"] = price_source
        field_sources["currency"] = price_source

    was_price = primary.was_price if primary is not None else None
    if was_price is not None:
        field_sources["was_price"] = FieldSource.hydration
    elif seller_type == SellerType.first_party:
        was_price = _hydration_was_price(attributes, issues)
        if was_price is not None:
            field_sources["was_price"] = FieldSource.hydration
    if was_price is None:
        was_price = _css_amount(selector, '[data-testid="was-price"]', "was_price", issues)
        if was_price is not None:
            field_sources["was_price"] = FieldSource.css

    if normalized is not None:
        promo_state = normalized.promo_state
        promo_label = normalized.promo_label
        is_available = normalized.is_available
    else:
        promo_state = PromoState.unknown
        promo_label = None
        is_available = None
    if attributes is not None:
        field_sources["promo_state"] = FieldSource.hydration
        if promo_label:
            field_sources["promo_label"] = FieldSource.hydration
    if was_price is not None and promo_state != PromoState.shown:
        promo_state = PromoState.shown
        field_sources["promo_state"] = field_sources.get("was_price", FieldSource.css)
    if offers:
        field_sources["is_available"] = FieldSource.jsonld
    elif attributes is not None and ("productStatus" in attributes or "purchasable" in attributes):
        field_sources["is_available"] = FieldSource.hydration

    retailer_product_id = product_id_from_url(url) or product_id_from_url(
        product.url if product else None
    )
    if retailer_product_id is None:
        raise ProductParseError(
            f"could not extract retailer product ID from {url!r} or JSON-LD URL"
        )

    _missing_field_issues(
        issues,
        product,
        name=name,
        brand=brand,
        ean=ean,
        category_path=category_path,
        image_url=image_url,
        attributes=product_attributes,
        offers=offers,
        price=price,
        is_available=is_available,
    )

    return ProductRecord(
        retailer_product_id=retailer_product_id,
        url=url,
        name=name,
        brand=brand,
        description=description,
        ean=ean,
        category_path=category_path,
        image_url=image_url,
        offers=offers,
        price=price,
        currency=currency,
        was_price=was_price,
        promo_state=promo_state,
        promo_label=promo_label,
        seller_name=seller_name,
        seller_type=seller_type,
        is_available=is_available,
        attributes=product_attributes,
        field_sources=field_sources,
        issues=tuple(issues),
    )


def _category_path(product: JsonLdProduct | None, breadcrumb: tuple[str, ...]) -> tuple[str, ...]:
    if breadcrumb:
        return breadcrumb
    if product is not None and product.category:
        return (product.category,)
    return ()


def _css_text(
    selector: Selector, css: str, field: str, issues: list[ExtractionIssue]
) -> str | None:
    nodes = selector.css(css)
    if len(nodes) > 1:
        issues.append(_issue(field, "ambiguous_css", f"expected one CSS match for {css!r}"))
        return None
    if not nodes:
        return None
    return nodes[0].get_all_text().strip() or None


def _css_price(selector: Selector, issues: list[ExtractionIssue]) -> Decimal | None:
    return _css_amount(selector, '[data-testid="product-price"]', "price", issues)


def _css_amount(
    selector: Selector, css: str, field: str, issues: list[ExtractionIssue]
) -> Decimal | None:
    text = _css_text(selector, css, field, issues)
    if text is None:
        return None
    amounts = _CSS_AMOUNT.findall(text)
    if len(amounts) != 1:
        issues.append(
            _issue(
                field,
                "invalid_css_price",
                f"expected one price amount, found {len(amounts)}",
            )
        )
        return None
    try:
        return parse_money(amounts[0].replace(",", ""))
    except ValueError as exc:
        issues.append(_issue(field, "invalid_css_price", str(exc)))
        return None


def _hydration_current_price(
    attributes: Mapping[str, Any] | None, issues: list[ExtractionIssue]
) -> Decimal | None:
    pricing = attributes.get("pricing") if attributes is not None else None
    if not isinstance(pricing, Mapping):
        return None
    current = pricing.get("currentPrice")
    if not isinstance(current, Mapping):
        return None
    return _optional_money(current.get("amountIncTax"), "price", issues)


def _hydration_was_price(
    attributes: Mapping[str, Any] | None, issues: list[ExtractionIssue]
) -> Decimal | None:
    pricing = attributes.get("pricing") if attributes is not None else None
    if not isinstance(pricing, Mapping):
        return None
    was_price = pricing.get("wasPrice")
    if not isinstance(was_price, Mapping):
        return None
    return _optional_money(was_price.get("amountIncTax"), "was_price", issues)


def _optional_money(value: Any, field: str, issues: list[ExtractionIssue]) -> Decimal | None:
    if value is None:
        return None
    try:
        return parse_money(value)
    except ValueError as exc:
        issues.append(_issue(field, "invalid_price", str(exc)))
        return None


def _hydration_currency(attributes: Mapping[str, Any] | None) -> str | None:
    pricing = attributes.get("pricing") if attributes is not None else None
    if isinstance(pricing, Mapping):
        return _text(pricing.get("currencyCode"))
    return None


def _primary_price_source(
    product: JsonLdProduct,
    primary: Offer,
    attributes: Mapping[str, Any] | None,
) -> FieldSource:
    hydration_seller = _text(attributes.get("sellerName")) if attributes is not None else None
    if any(
        raw.channel_raw == primary.channel_raw
        and raw.price == primary.price
        and (raw.seller_name or hydration_seller) == primary.seller_name
        for raw in product.offers
    ):
        return FieldSource.jsonld
    return FieldSource.hydration


def _seller_source(
    product: JsonLdProduct | None,
    attributes: Mapping[str, Any] | None,
    seller_name: str | None,
) -> FieldSource | None:
    if seller_name is None:
        return None
    if product is not None and any(offer.seller_name == seller_name for offer in product.offers):
        return FieldSource.jsonld
    if product is not None and product.attributes.get("Sold by") == seller_name:
        return FieldSource.jsonld
    if attributes is not None and _text(attributes.get("sellerName")) == seller_name:
        return FieldSource.hydration
    return None


def _seller_type(seller_name: str | None) -> SellerType:
    if seller_name is None:
        return SellerType.unknown
    if seller_name.strip().casefold() == "b&q":
        return SellerType.first_party
    return SellerType.marketplace


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _missing_field_issues(
    issues: list[ExtractionIssue],
    product: JsonLdProduct | None,
    *,
    name: str | None,
    brand: str | None,
    ean: str | None,
    category_path: tuple[str, ...],
    image_url: str | None,
    attributes: dict[str, str],
    offers: tuple[Any, ...],
    price: Decimal | None,
    is_available: bool | None,
) -> None:
    fields = {
        "name": name,
        "brand": brand,
        "ean": ean,
        "category_path": category_path or None,
        "image_url": image_url,
        "attributes": attributes or None,
        "offers": offers or None,
    }
    if price is None and is_available is not False:
        fields["price"] = None
    if product is None:
        fields.update(
            {
                "brand": None,
                "ean": None,
                "category_path": None,
                "image_url": None,
                "attributes": None,
                "offers": None,
            }
        )
    for field, value in fields.items():
        if value is None:
            issues.append(_issue(field, "missing_field", "no supported source provided a value"))


def _issue(field: str, code: str, detail: str) -> ExtractionIssue:
    return ExtractionIssue(field=field, code=code, detail=detail)
