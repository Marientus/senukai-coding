"""Extract schema.org Product data from a page's JSON-LD blocks.

The site writes JSON-LD with HTML entities inside the JSON strings
(``"Painting &amp; decorating"``), so every string is unescaped exactly once.
Prices are kept as ``Decimal``; ``AggregateOffer.lowPrice`` is deliberately
ignored because it belongs to one seller, not to the product.
"""

from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from scrapling.parser import Selector

from bqscraper.models import ExtractionIssue
from bqscraper.values import parse_money

OfferShape = Literal["list", "offer", "aggregate", "none"]


@dataclass(frozen=True)
class JsonLdOffer:
    seller_name: str | None
    seller_id_or_url: str | None
    channel_raw: str | None
    delivery_method: str | None
    store_branch_code: str | None
    price: Decimal | None
    currency: str | None
    availability_raw: str | None
    url: str | None


@dataclass(frozen=True)
class JsonLdProduct:
    name: str | None
    description: str | None
    url: str | None
    gtin: str | None
    brand: str | None
    category: str | None
    image_urls: tuple[str, ...]
    attributes: dict[str, str]
    offer_shape: OfferShape
    offers: tuple[JsonLdOffer, ...]
    model_number: str | None = None
    mpn: str | None = None


@dataclass(frozen=True)
class JsonLdPage:
    product: JsonLdProduct | None
    breadcrumb: tuple[str, ...] = ()
    issues: tuple[ExtractionIssue, ...] = field(default=())


def extract_jsonld(page_html: str) -> JsonLdPage:
    issues: list[ExtractionIssue] = []
    nodes: list[dict[str, Any]] = []
    blocks = Selector(page_html).css('script[type="application/ld+json"]::text').getall()
    if not blocks:
        issues.append(_issue("jsonld", "missing", "no application/ld+json block"))
    for index, raw in enumerate(blocks):
        try:
            data = json.loads(str(raw), parse_float=Decimal)
        except ValueError as exc:
            issues.append(_issue("jsonld", "malformed_json", f"block {index}: {exc}"))
            continue
        nodes.extend(_flatten_nodes(data))

    product_node = next((n for n in nodes if _has_type(n, "Product")), None)
    crumb_node = next((n for n in nodes if _has_type(n, "BreadcrumbList")), None)
    breadcrumb = _breadcrumb(crumb_node) if crumb_node else ()
    if product_node is None:
        if blocks:
            issues.append(_issue("jsonld", "product_missing", "no Product node"))
        return JsonLdPage(product=None, breadcrumb=breadcrumb, issues=tuple(issues))
    product = _product(product_node, issues)
    return JsonLdPage(product=product, breadcrumb=breadcrumb, issues=tuple(issues))


def _flatten_nodes(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [n for item in data for n in _flatten_nodes(item)]
    if not isinstance(data, dict):
        return []
    graph = data.get("@graph")
    if isinstance(graph, list):
        return _flatten_nodes(graph)
    return [data]


def _has_type(node: dict[str, Any], wanted: str) -> bool:
    kind = node.get("@type")
    return kind == wanted or (isinstance(kind, list) and wanted in kind)


def _product(node: dict[str, Any], issues: list[ExtractionIssue]) -> JsonLdProduct:
    shape, raw_offers = _offer_nodes(node.get("offers"))
    return JsonLdProduct(
        name=_text(node.get("name")),
        description=_text(node.get("description")),
        url=_text(node.get("url")),
        gtin=_gtin(node),
        brand=_text(_name_of(node.get("brand"))),
        category=_text(node.get("category")),
        image_urls=_texts(node.get("image")),
        attributes=_attributes(node),
        offer_shape=shape,
        offers=tuple(_offer(o, i, issues) for i, o in enumerate(raw_offers)),
        model_number=_text(_scalar(node.get("model"))),
        mpn=_text(_scalar(node.get("mpn"))),
    )


def _offer_nodes(offers: Any) -> tuple[OfferShape, list[dict[str, Any]]]:
    if isinstance(offers, list):
        return "list", [o for o in offers if isinstance(o, dict)]
    if isinstance(offers, dict):
        if _has_type(offers, "AggregateOffer"):
            inner = offers.get("offers")
            _, nested = _offer_nodes(inner)
            return "aggregate", nested
        return "offer", [offers]
    return "none", []


def _offer(node: dict[str, Any], index: int, issues: list[ExtractionIssue]) -> JsonLdOffer:
    seller = node.get("seller")
    location = node.get("availableAtOrFrom")
    return JsonLdOffer(
        seller_name=_text(_name_of(seller)),
        seller_id_or_url=_identifier_of(seller),
        channel_raw=_text(node.get("description")),
        delivery_method=_text(node.get("availableDeliveryMethod")),
        store_branch_code=_branch_code(location),
        price=_price(node.get("price"), index, issues),
        currency=_text(node.get("priceCurrency")),
        availability_raw=_text(node.get("availability")),
        url=_text(node.get("url")),
    )


def _price(value: Any, index: int, issues: list[ExtractionIssue]) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return parse_money(value)
    except ValueError as exc:
        issues.append(_issue(f"offers[{index}].price", "invalid_price", str(exc)))
        return None


def _gtin(node: dict[str, Any]) -> str | None:
    for key in ("gtin13", "gtin", "gtin14", "gtin12", "gtin8"):
        value = _text(node.get(key))
        if value:
            return value
    return None


def _attributes(node: dict[str, Any]) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for prop in node.get("additionalProperty") or []:
        if not isinstance(prop, dict):
            continue
        name, value = _text(prop.get("name")), _text(_scalar(prop.get("value")))
        if name and value is not None:
            attributes[name] = value
    for key in ("color", "material"):
        value = _text(node.get(key))
        if value:
            attributes.setdefault(key, value)
    return attributes


def _breadcrumb(node: dict[str, Any]) -> tuple[str, ...]:
    items = [i for i in node.get("itemListElement") or [] if isinstance(i, dict)]
    items.sort(key=lambda i: i.get("position") or 0)
    return tuple(name for i in items if (name := _text(_name_of(i))))


def _name_of(value: Any) -> Any:
    return value.get("name") if isinstance(value, dict) else value


def _identifier_of(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    return _text(value.get("url")) or _text(value.get("@id"))


def _branch_code(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    return _text(value.get("branchCode"))


def _scalar(value: Any) -> Any:
    return str(value) if isinstance(value, int | Decimal) and not isinstance(value, bool) else value


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return html.unescape(value).strip() or None


def _texts(value: Any) -> tuple[str, ...]:
    values = value if isinstance(value, list) else [value]
    return tuple(t for v in values if (t := _text(v)))


def _issue(field_name: str, code: str, detail: str) -> ExtractionIssue:
    return ExtractionIssue(field=field_name, code=code, detail=detail)
