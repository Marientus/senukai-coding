"""Versioned canonical hashing for product observations."""

import hashlib
import json
from decimal import Decimal
from typing import Any

from bqscraper.models import Offer, ProductRecord

HASH_SCHEMA_VERSION = 1


def canonical_content_hash(product: ProductRecord) -> str:
    """Hash normalized product and offer values, excluding URLs and provenance metadata."""
    offers = [_offer_content(offer) for offer in product.offers]
    offers.sort(key=_canonical_json)
    content = {
        "hash_schema_version": HASH_SCHEMA_VERSION,
        "product": {
            "retailer_product_id": product.retailer_product_id,
            "name": product.name,
            "brand": product.brand,
            "description": product.description,
            "ean": product.ean,
            "category_path": list(product.category_path),
            "image_url": product.image_url,
            "offers": offers,
            "price": _decimal_text(product.price),
            "currency": product.currency,
            "was_price": _decimal_text(product.was_price),
            "promo_state": product.promo_state.value,
            "promo_label": product.promo_label,
            "seller_name": product.seller_name,
            "seller_type": product.seller_type.value,
            "is_available": product.is_available,
            "attributes": product.attributes,
        },
    }
    return hashlib.sha256(_canonical_json(content)).hexdigest()


def _offer_content(offer: Offer) -> dict[str, Any]:
    return {
        "offer_key": offer.offer_key,
        "channel": offer.channel.value,
        "seller_name": offer.seller_name,
        "seller_id_or_url": offer.seller_id_or_url,
        "store_branch_code": offer.store_branch_code,
        "price": _decimal_text(offer.price),
        "currency": offer.currency,
        "availability": offer.availability.value,
        "was_price": _decimal_text(offer.was_price),
        "promo_state": offer.promo_state.value,
        "promo_label": offer.promo_label,
    }


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    if not value.is_finite():
        raise ValueError("canonical content cannot contain a non-finite Decimal")
    if value.is_zero():
        return "0"
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):
        raise ValueError("canonical content cannot contain a non-finite Decimal")
    significant = list(digits)
    while significant[-1] == 0:
        significant.pop()
        exponent += 1
    coefficient = "".join(str(digit) for digit in significant)
    if exponent >= 0:
        normalized = coefficient + ("0" * exponent)
    else:
        point = len(coefficient) + exponent
        if point > 0:
            normalized = f"{coefficient[:point]}.{coefficient[point:]}"
        else:
            normalized = f"0.{'0' * -point}{coefficient}"
    return f"-{normalized}" if sign else normalized


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
