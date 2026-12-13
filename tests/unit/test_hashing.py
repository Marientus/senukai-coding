"""Contract tests for the canonical product-content hash API."""

from decimal import Decimal
from typing import Any

import pytest

from bqscraper import hashing
from bqscraper.hashing import HASH_SCHEMA_VERSION, canonical_content_hash
from bqscraper.models import (
    Availability,
    Channel,
    ExtractionIssue,
    FieldSource,
    Offer,
    ProductRecord,
    PromoState,
)


def _offer(**overrides: Any) -> Offer:
    data: dict[str, Any] = {
        "offer_key": "home_delivery|bq",
        "channel": Channel.home_delivery,
        "channel_raw": None,
        "seller_name": "B&Q",
        "seller_id_or_url": None,
        "store_branch_code": None,
        "price": Decimal("12.50"),
        "currency": "GBP",
        "availability": Availability.in_stock,
        "availability_raw": None,
        "was_price": None,
    }
    data.update(overrides)
    return Offer(**data)


def _record(**overrides: Any) -> ProductRecord:
    data: dict[str, Any] = {
        "retailer_product_id": "123",
        "url": "https://www.diy.com/p/123",
    }
    data.update(overrides)
    return ProductRecord(**data)


def test_hash_is_lowercase_sha256_hex() -> None:
    digest = canonical_content_hash(_record())

    assert len(digest) == 64
    assert all(character in "0123456789abcdef" for character in digest)


def test_offer_tuple_order_does_not_change_hash() -> None:
    offers = (
        _offer(offer_key="home_delivery|bq", price=Decimal("12.50")),
        _offer(
            offer_key="click_and_collect|bq",
            channel=Channel.click_and_collect,
            price=Decimal("14.00"),
        ),
    )

    assert canonical_content_hash(_record(offers=offers)) == canonical_content_hash(
        _record(offers=tuple(reversed(offers)))
    )


def test_offer_content_changes_hash() -> None:
    current = _record(offers=(_offer(price=Decimal("12.50")),))
    changed = _record(offers=(_offer(price=Decimal("12.51")),))

    assert canonical_content_hash(current) != canonical_content_hash(changed)


def test_decimal_scale_does_not_change_hash() -> None:
    first = _record(
        price=Decimal("12.5"),
        was_price=Decimal("15.00"),
        offers=(_offer(price=Decimal("12.500"), was_price=Decimal("15.0")),),
    )
    scaled = _record(
        price=Decimal("12.5000"),
        was_price=Decimal("15"),
        offers=(_offer(price=Decimal("12.50"), was_price=Decimal("15.000")),),
    )

    assert canonical_content_hash(first) == canonical_content_hash(scaled)


def test_large_decimal_hash_is_not_rounded_by_decimal_context() -> None:
    exact = Decimal("123456789012345678901234567890")
    scaled = Decimal("123456789012345678901234567890.00")

    assert canonical_content_hash(_record(price=exact)) == canonical_content_hash(
        _record(price=scaled)
    )


def test_url_issues_and_field_sources_do_not_change_hash() -> None:
    first = _record()
    with_metadata = _record(
        url="https://www.diy.com/p/a-different-url",
        issues=(ExtractionIssue(field="name", code="fallback", detail="Used fallback source"),),
        field_sources={"name": FieldSource.css},
    )

    assert canonical_content_hash(first) == canonical_content_hash(with_metadata)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Updated product name"),
        ("description", "Updated product description"),
        ("attributes", {"colour": "blue"}),
    ],
)
def test_content_fields_change_hash(field: str, value: object) -> None:
    assert canonical_content_hash(_record()) != canonical_content_hash(_record(**{field: value}))


def test_verified_promotion_facts_change_hash() -> None:
    unverified = _record()
    verified_promotion = _record(
        promo_state=PromoState.shown,
        promo_label="Save when you spend more",
    )

    assert canonical_content_hash(unverified) != canonical_content_hash(verified_promotion)


def test_unknown_promotion_is_distinct_from_confirmed_no_promotion() -> None:
    unknown = _record(promo_state=PromoState.unknown)
    confirmed_none = _record(promo_state=PromoState.no_promo)

    assert canonical_content_hash(unknown) != canonical_content_hash(confirmed_none)


def test_a_to_b_to_a_returns_each_content_hash() -> None:
    record_a = _record(name="Product A")
    record_b = record_a.model_copy(update={"name": "Product B"})

    hash_a = canonical_content_hash(record_a)
    hash_b = canonical_content_hash(record_b)

    assert hash_a != hash_b
    assert canonical_content_hash(record_a) == hash_a
    assert canonical_content_hash(record_b) == hash_b


def test_schema_version_is_positive_and_included_in_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert HASH_SCHEMA_VERSION > 0
    record = _record()
    original_hash = canonical_content_hash(record)

    monkeypatch.setattr(hashing, "HASH_SCHEMA_VERSION", HASH_SCHEMA_VERSION + 1)

    assert canonical_content_hash(record) != original_hash
