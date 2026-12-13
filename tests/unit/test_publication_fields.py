from __future__ import annotations

from typing import Any

import pytest

from bqscraper.publish import _changed_fields

_BASE = {
    "name": "Widget",
    "description": None,
    "brand": "Brand",
    "ean": None,
    "price": "10.00",
    "currency": "GBP",
    "was_price": None,
    "promo_state": "no_promo",
    "promo_label": None,
    "category_path": ["Widgets"],
    "seller_name": "B&Q",
    "seller_type": "first_party",
    "offers": [],
    "is_available": True,
    "image_url": "https://media.diy.com/is/image/widget",
    "attributes": {},
    "content_hash": "a" * 64,
}


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("price", "12.00", ["price"]),
        ("was_price", "15.00", ["promotion"]),
        ("is_available", False, ["availability"]),
        ("seller_name", "Marketplace seller", ["seller/offers"]),
        ("offers", [{"offer_key": "delivery|bq"}], ["seller/offers"]),
        ("name", "New widget", ["other"]),
        ("category_path", ["Tools"], ["other"]),
    ],
)
def test_changed_fields_maps_content_changes_to_business_groups(
    field: str,
    value: Any,
    expected: list[str],
) -> None:
    current = {**_BASE, field: value}

    assert _changed_fields(_BASE, current) == expected


def test_hash_only_change_can_have_no_changed_field_group() -> None:
    current = {**_BASE, "content_hash": "b" * 64}

    assert _changed_fields(_BASE, current) == []
