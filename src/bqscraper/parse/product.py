"""Assemble page-level extractors into the canonical product record."""

from __future__ import annotations

import re
from collections.abc import Mapping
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
PRICE_DISPLAY_MISMATCH = "price_display_mismatch"


class ProductParseError(ValueError):
    """A product page cannot be assembled into a valid product record."""


def parse_product(page_html: bytes | str, url: str) -> ProductRecord:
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

    normalized = normalize_offers(product, attributes) if product is not None else None
    if normalized is not None:
        issues.extend(normalized.issues)

    selector = Selector(page_html)
    field_sources: dict[str, FieldSource] = {}
    specs = _technical_specs(attributes)
    displayed_name = _css_text(selector, '[data-testid="product-name"]', "name", issues)
    name = product.name if product is not None else None
    if name:
        field_sources["name"] = FieldSource.jsonld
        # The heading often reorders the same words ("X, Pack of 2" vs "Pack of 2 X").
        if displayed_name and _words(name) != _words(displayed_name):
            issues.append(_source_mismatch("name", name, displayed_name))
    elif displayed_name:
        name = displayed_name
        field_sources["name"] = FieldSource.css

    brand = product.brand if product is not None else None
    if brand:
        field_sources["brand"] = FieldSource.jsonld
        for label, value in specs:
            if label == "brand" and _comparison_text(brand) != _comparison_text(value):
                issues.append(_source_mismatch("brand", brand, value))
                break

    description = product.description if product is not None else None
    if description:
        field_sources["description"] = FieldSource.jsonld

    ean = _barcode(product, attributes, field_sources, issues)

    category_path = _category_path(product, jsonld.breadcrumb)
    if category_path:
        field_sources["category_path"] = FieldSource.jsonld

    image_url = product.image_urls[0] if product and product.image_urls else None
    if image_url:
        field_sources["image_url"] = FieldSource.jsonld

    if product is not None and product.attributes:
        field_sources["attributes"] = FieldSource.jsonld
    product_attributes = _product_attributes(product, specs, field_sources, issues)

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
        if price_source != FieldSource.css:
            displayed = _css_amount(selector, '[data-testid="product-price"]', "price", [])
            if displayed is not None and displayed != price:
                issues.append(
                    _issue(
                        "price",
                        PRICE_DISPLAY_MISMATCH,
                        f"parsed {price} but the page displays {displayed}",
                    )
                )

    was_price = primary.was_price if primary is not None else None
    if was_price is not None:
        field_sources["was_price"] = FieldSource.hydration
    elif seller_type == SellerType.first_party:
        was_price = _hydration_was_price(attributes, issues)
        if was_price is not None:
            field_sources["was_price"] = FieldSource.hydration
    displayed_was_price = _css_amount(selector, '[data-testid="was-price"]', "was_price", issues)
    # The page is the reference: a shopper sees the displayed "Was" amount.
    if displayed_was_price is not None and displayed_was_price != was_price:
        if was_price is not None:
            issues.append(_source_mismatch("was_price", str(was_price), str(displayed_was_price)))
        was_price = displayed_was_price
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


def _barcode(
    product: JsonLdProduct | None,
    attributes: Mapping[str, Any] | None,
    field_sources: dict[str, FieldSource],
    issues: list[ExtractionIssue],
) -> str | None:
    barcode = None
    for value, source in (
        (product.gtin if product is not None else None, FieldSource.jsonld),
        (_text(attributes.get("ean")) if attributes is not None else None, FieldSource.hydration),
    ):
        if value is None:
            continue
        if not is_valid_gtin(value):
            issues.append(
                _issue("ean", "invalid_ean", f"{source.value} supplied invalid GTIN {value!r}")
            )
        elif barcode is None:
            barcode = value
            field_sources["ean"] = source
        elif barcode.zfill(14) != value.zfill(14):
            issues.append(_source_mismatch("ean", barcode, value))
            del field_sources["ean"]
            return None
    return barcode


def _technical_specs(attributes: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    specs = attributes.get("technicalSpecifications") if attributes is not None else None
    if not isinstance(specs, list):
        return ()
    return tuple(
        (_comparison_text(label), value)
        for entry in specs
        if isinstance(entry, Mapping)
        and (label := _text(entry.get("name")))
        and (value := _text(entry.get("value")))
    )


def _product_attributes(
    product: JsonLdProduct | None,
    specs: tuple[tuple[str, str], ...],
    field_sources: dict[str, FieldSource],
    issues: list[ExtractionIssue],
) -> dict[str, str]:
    jsonld = product.attributes if product is not None else {}
    result = jsonld.copy()
    for field, labels, explicit in (
        (
            "model_number",
            {"model name/number", "model number", "model_number"},
            product.model_number if product is not None else None,
        ),
        ("mpn", {"mpn", "manufacturer part number"}, product.mpn if product is not None else None),
        ("pack_quantity", {"pack quantity", "pack_quantity"}, None),
    ):
        result.pop(field, None)
        candidates = [(explicit, FieldSource.jsonld)] if explicit else []
        candidates.extend(
            (value, FieldSource.jsonld)
            for label, value in jsonld.items()
            if _comparison_text(label) in labels
        )
        candidates.extend(
            (value, FieldSource.hydration) for label, value in specs if label in labels
        )
        candidates = [
            (value, source)
            for value, source in candidates
            if _comparison_text(value) not in {"-", "n/a", "not applicable"}
        ]
        if not candidates:
            continue
        value, source = candidates[0]
        other = next(
            (text for text, _ in candidates if _comparison_text(text) != _comparison_text(value)),
            None,
        )
        if other is not None:
            issues.append(_source_mismatch(field, value, other))
        else:
            result[field] = value
            field_sources[field] = source
    return result


def _comparison_text(value: str) -> str:
    return " ".join(value.split()).casefold()


def _words(value: str) -> list[str]:
    return sorted(re.findall(r"\w+", value.casefold()))


def _source_mismatch(field: str, value: str, other: str) -> ExtractionIssue:
    return _issue(field, "source_mismatch", f"page sources disagree: {value!r} vs {other!r}")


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
                "offers": None,
            }
        )
    for field, value in fields.items():
        if value is None:
            issues.append(_issue(field, "missing_field", "no supported source provided a value"))


def _issue(field: str, code: str, detail: str) -> ExtractionIssue:
    return ExtractionIssue(field=field, code=code, detail=detail)
