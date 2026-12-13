"""Normalize JSON-LD offers with seller and pricing details from page state."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bqscraper.models import (
    Availability,
    Channel,
    ExtractionIssue,
    Offer,
    PromoState,
    SellerType,
)
from bqscraper.parse.jsonld import JsonLdProduct
from bqscraper.values import parse_money

PRIMARY_OFFER_POLICY_VERSION = 2
_CURRENCY = "GBP"


@dataclass(frozen=True)
class OfferNormalization:
    offers: tuple[Offer, ...]
    primary: Offer | None
    is_available: bool | None
    promo_state: PromoState
    promo_label: str | None
    issues: tuple[ExtractionIssue, ...]
    seller_type: SellerType


def normalize_offers(
    jsonld_product: JsonLdProduct,
    attributes: Mapping[str, Any] | None,
    observed_at: datetime,
) -> OfferNormalization:
    """Combine seller×channel JSON-LD offers with hydration pricing and labels."""
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone-aware")
    observed_at = observed_at.astimezone(UTC)

    state = attributes or {}
    issues: list[ExtractionIssue] = []
    hydrated = _hydration_offers(state)
    hydration_seller = _text(state.get("sellerName"))
    pricing = state.get("pricing")
    pricing = pricing if isinstance(pricing, Mapping) else {}
    current_price = _money_at(
        pricing, "currentPrice", "amountIncTax", issues, "pricing.currentPrice"
    )
    first_party_was_price = _money_at(
        pricing, "wasPrice", "amountIncTax", issues, "pricing.wasPrice"
    )
    promo_label = _promotion_label(state)
    offers: list[Offer] = []

    for raw, count in Counter(jsonld_product.offers).items():
        if count > 1:
            issues.append(
                _issue(
                    "offers",
                    "duplicate_source_offer_removed",
                    f"removed {count - 1} identical source offers for seller {raw.seller_name!r}",
                )
            )
        seller_name = raw.seller_name or hydration_seller
        seller_type = _seller_type(seller_name)
        seller_matches = _matching_hydration(raw.seller_name or seller_name, hydrated)
        hydration = _select_hydration(seller_matches, raw.price)
        if len(seller_matches) > 1 and hydration is None:
            issues.append(
                _issue(
                    "offers",
                    "ambiguous_hydration_offer",
                    f"could not uniquely match hydration data for seller {seller_name!r}",
                )
            )

        price = raw.price
        if price is None and seller_type == SellerType.first_party:
            price = current_price
        if price is None and hydration is not None:
            price = _hydration_money(hydration.get("price"), issues, "offers.price")
            if price is None:
                price = _hydration_money(
                    hydration.get("discountPrice"), issues, "offers.discountPrice"
                )

        was_price = None
        if seller_type == SellerType.first_party:
            was_price = first_party_was_price
        elif seller_type == SellerType.marketplace and hydration is not None:
            was_price = _marketplace_was_price(hydration, price, observed_at, issues)

        seller_id = _text_or_number(hydration.get("sellerId")) if hydration is not None else None
        offer_id = _text_or_number(hydration.get("id")) if hydration is not None else None
        seller_id_or_url = (
            seller_id
            or raw.seller_id_or_url
            or _text_or_number(hydration.get("sellerUrl") if hydration else None)
        )
        store_branch_code = raw.store_branch_code or "none"
        channel = _channel(raw.channel_raw)
        availability = _availability(raw.availability_raw)
        # diy.com product pages omit the store for these channel-level offers.
        currency = (
            raw.currency
            or (_text(hydration.get("currencyIsoCode")) if hydration is not None else None)
            or _text(pricing.get("currencyCode"))
            # Unpriced B&Q UK offers omit currency in JSON-LD; their market is GBP.
            or _CURRENCY
        )
        seller_identity = seller_id_or_url or _identity_text(seller_name) or "unknown"
        key = "|".join((seller_identity, channel.value, store_branch_code, offer_id or "jsonld"))

        offers.append(
            Offer(
                offer_key=key,
                channel=channel,
                channel_raw=raw.channel_raw,
                seller_name=seller_name,
                seller_id_or_url=seller_id_or_url,
                store_branch_code=store_branch_code,
                price=price,
                currency=currency,
                availability=availability,
                availability_raw=raw.availability_raw,
                was_price=was_price,
                promo_state=PromoState.shown
                if promo_label or was_price is not None
                else PromoState.unknown,
                promo_label=promo_label,
            )
        )

    counts = Counter(offer.offer_key for offer in offers)
    for key, count in counts.items():
        if count > 1:
            issues.append(
                _issue(
                    "offers",
                    "duplicate_offer_key",
                    f"offer key {key!r} occurs {count} times; duplicate rows were preserved",
                )
            )
    normalized = tuple(sorted(offers, key=_offer_sort_key))
    primary = _primary(normalized, hydration_seller)
    is_available = _is_available(normalized, state)

    if promo_label or any(offer.was_price is not None for offer in normalized):
        promo_state = PromoState.shown
    elif any(key in state for key in ("promotion", "merchandisingTag", "merchandisingTags")):
        promo_state = PromoState.no_promo
    else:
        promo_state = PromoState.unknown

    return OfferNormalization(
        offers=normalized,
        primary=primary,
        is_available=is_available,
        promo_state=promo_state,
        promo_label=promo_label,
        issues=tuple(issues),
        seller_type=_seller_type(primary.seller_name) if primary else SellerType.unknown,
    )


def _hydration_offers(state: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    offers = state.get("offers")
    if not isinstance(offers, list):
        return ()
    return tuple(item for item in offers if isinstance(item, Mapping))


def _matching_hydration(
    seller_name: str | None, hydrated: tuple[Mapping[str, Any], ...]
) -> tuple[Mapping[str, Any], ...]:
    identity = _identity_text(seller_name)
    if identity is None:
        return ()
    return tuple(
        item for item in hydrated if _identity_text(_text(item.get("sellerName"))) == identity
    )


def _select_hydration(
    matches: tuple[Mapping[str, Any], ...], price: Decimal | None
) -> Mapping[str, Any] | None:
    if len(matches) == 1:
        return matches[0]
    if price is not None:
        price_matches = tuple(
            item
            for item in matches
            if _hydration_value_matches(item.get("price"), price)
            or _hydration_value_matches(item.get("discountPrice"), price)
        )
        if len(price_matches) == 1:
            return price_matches[0]
    return None


def _hydration_value_matches(value: Any, price: Decimal) -> bool:
    try:
        return parse_money(value) == price
    except ValueError:
        return False


def _marketplace_was_price(
    hydration: Mapping[str, Any],
    price: Decimal | None,
    observed_at: datetime,
    issues: list[ExtractionIssue],
) -> Decimal | None:
    if price is None:
        return None
    start_raw, end_raw = hydration.get("discountStartDate"), hydration.get("discountEndDate")
    discount_price_raw = hydration.get("discountPrice")
    has_window_evidence = (
        start_raw is not None or end_raw is not None or discount_price_raw is not None
    )
    if not has_window_evidence:
        return None
    start = _date_bound(start_raw, issues, "offers.discountStartDate")
    end = _date_bound(end_raw, issues, "offers.discountEndDate")
    if (start_raw is not None and start is None) or (end_raw is not None and end is None):
        return None
    if start is not None and observed_at < start:
        return None
    if end is not None and observed_at > end:
        return None
    origin_price = _hydration_money(hydration.get("originPrice"), issues, "offers.originPrice")
    if origin_price is not None and origin_price > price:
        return origin_price
    return None


def _money_at(
    value: Mapping[str, Any],
    parent: str,
    child: str,
    issues: list[ExtractionIssue],
    field: str,
) -> Decimal | None:
    nested = value.get(parent)
    if not isinstance(nested, Mapping):
        return None
    return _hydration_money(nested.get(child), issues, field)


def _hydration_money(value: Any, issues: list[ExtractionIssue], field: str) -> Decimal | None:
    if value is None:
        return None
    try:
        return parse_money(value)
    except ValueError as exc:
        issues.append(_issue(field, "invalid_price", str(exc)))
        return None


def _date_bound(value: Any, issues: list[ExtractionIssue], field: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            issues.append(_issue(field, "invalid_discount_date", str(exc)))
            return None
    else:
        issues.append(
            _issue(field, "invalid_discount_date", f"unsupported date type {type(value).__name__}")
        )
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _channel(raw: str | None) -> Channel:
    channels = {
        "home delivery": Channel.home_delivery,
        "click and collect": Channel.click_and_collect,
        "in-store purchase": Channel.in_store,
    }
    return channels.get((raw or "").strip().casefold(), Channel.unknown)


def _availability(raw: str | None) -> Availability:
    token = (raw or "").rstrip("/").rsplit("/", 1)[-1].casefold()
    if token == "instock":
        return Availability.in_stock
    if token in {"outofstock", "soldout"}:
        return Availability.out_of_stock
    if token in {"limitedavailability", "onlineonly"}:
        return Availability.limited
    if token in {"preorder", "presale"}:
        return Availability.preorder
    return Availability.unknown


def _seller_type(seller_name: str | None) -> SellerType:
    if seller_name is None:
        return SellerType.unknown
    return (
        SellerType.first_party
        if seller_name.strip().casefold() == "b&q"
        else SellerType.marketplace
    )


def _is_available(offers: tuple[Offer, ...], state: Mapping[str, Any]) -> bool | None:
    positive = {Availability.in_stock, Availability.limited, Availability.preorder}
    if any(offer.availability in positive for offer in offers):
        return True
    if offers:
        if all(offer.availability == Availability.out_of_stock for offer in offers):
            return False
        return None
    status = _text(state.get("productStatus"))
    if status and status.casefold() in {"notforsale", "discontinued"}:
        return False
    if state.get("purchasable") is False:
        return False
    return None


def _primary(offers: tuple[Offer, ...], featured_seller: str | None) -> Offer | None:
    if not offers:
        return None
    # The page's featured seller is the price a shopper sees; other sellers stay in `offers`.
    featured = _identity_text(featured_seller)
    if featured:
        offers = (
            tuple(offer for offer in offers if _identity_text(offer.seller_name) == featured)
            or offers
        )
    delivery = tuple(offer for offer in offers if offer.channel == Channel.home_delivery)
    available = tuple(
        offer
        for offer in offers
        if offer.availability
        in {Availability.in_stock, Availability.limited, Availability.preorder}
    )
    candidates = delivery or available or offers
    return min(
        candidates,
        key=lambda offer: (
            _availability_rank(offer.availability),
            offer.price is None,
            offer.price if offer.price is not None else Decimal("Infinity"),
            offer.offer_key,
        ),
    )


def _availability_rank(availability: Availability) -> int:
    if availability in {Availability.in_stock, Availability.limited, Availability.preorder}:
        return 0
    if availability == Availability.unknown:
        return 1
    return 2


def _offer_sort_key(offer: Offer) -> tuple[str, str, str, bool, Decimal, str]:
    return (
        offer.offer_key,
        offer.channel_raw or "",
        offer.seller_name or "",
        offer.price is None,
        offer.price if offer.price is not None else Decimal("Infinity"),
        offer.availability.value,
    )


def _promotion_label(state: Mapping[str, Any]) -> str | None:
    labels: list[str] = []
    promotion = _text(state.get("promotion"))
    if promotion:
        labels.append(promotion)
    for key in ("merchandisingTag", "merchandisingTags"):
        tags = state.get(key)
        if isinstance(tags, Mapping):
            tags = [tags]
        if isinstance(tags, list):
            for tag in tags:
                value = _text(tag.get("text")) if isinstance(tag, Mapping) else _text(tag)
                if value and value not in labels:
                    labels.append(value)
    return "; ".join(labels) or None


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _text_or_number(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _identity_text(value: str | None) -> str | None:
    if value is None:
        return None
    return " ".join(value.split()).casefold()


def _issue(field: str, code: str, detail: str) -> ExtractionIssue:
    return ExtractionIssue(field=field, code=code, detail=detail)
