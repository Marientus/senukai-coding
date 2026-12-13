from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from bqscraper.models import Availability, Channel, Offer, ProductRecord


def _offer(**overrides: Any) -> Offer:
    data: dict[str, Any] = {
        "offer_key": "home_delivery|bq",
        "channel": Channel.home_delivery,
        "channel_raw": None,
        "seller_name": "B&Q",
        "seller_id_or_url": None,
        "store_branch_code": None,
        "price": Decimal("15.71"),
        "currency": "GBP",
        "availability": Availability.in_stock,
        "availability_raw": None,
        "was_price": Decimal("19.99"),
    }
    data.update(overrides)
    return Offer(**data)


def _record(**overrides: Any) -> ProductRecord:
    data: dict[str, Any] = {"retailer_product_id": "123", "url": "https://www.diy.com/p/123"}
    data.update(overrides)
    return ProductRecord(**data)


def test_offer_accepts_gbp() -> None:
    assert _offer(currency="GBP").currency == "GBP"


@pytest.mark.parametrize("currency", ["gbp", "GBPX"])
def test_offer_rejects_bad_currency(currency: str) -> None:
    with pytest.raises(ValidationError):
        _offer(currency=currency)


def test_offer_rejects_float_price() -> None:
    with pytest.raises(ValidationError):
        _offer(price=12.99)


def test_is_available_none_survives_round_trip() -> None:
    record = _record(is_available=None)
    restored = ProductRecord.model_validate(record.model_dump())
    assert restored.is_available is None


def test_ean_valid() -> None:
    assert _record(ean="5093300964864").ean_valid is False
    assert _record(ean="5093300964863").ean_valid is True
    assert _record().ean_valid is None


def test_non_digit_ean_rejected() -> None:
    with pytest.raises(ValidationError):
        _record(ean="50933OO964863")


def test_models_frozen_and_forbid_extra() -> None:
    record = _record()
    with pytest.raises(ValidationError):
        record.name = "x"  # type: ignore[misc]
    with pytest.raises(ValidationError):
        _record(unknown_field="x")
    with pytest.raises(ValidationError):
        _offer().price = Decimal("1")  # type: ignore[misc]
    with pytest.raises(ValidationError):
        _offer(unknown_field="x")


def test_json_round_trip_preserves_decimals() -> None:
    record = _record(offers=(_offer(),), price=Decimal("15.71"), was_price=Decimal("19.99"))
    restored = ProductRecord.model_validate_json(record.model_dump_json())
    assert restored == record
    assert restored.offers[0].price == Decimal("15.71")
    assert restored.offers[0].was_price == Decimal("19.99")
