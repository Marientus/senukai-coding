from decimal import Decimal

import pytest

from bqscraper.values import is_valid_gtin, parse_money


def test_parse_money_accepts_str_int_decimal() -> None:
    assert parse_money("12.99") == Decimal("12.99")
    assert parse_money(" 12.99 ") == Decimal("12.99")
    assert parse_money(0) == Decimal(0)
    assert parse_money(Decimal("1.5")) == Decimal("1.5")


@pytest.mark.parametrize("value", [12.99, True, "-1", "NaN", "inf", "abc", "£12.99", ""])
def test_parse_money_rejects(value: object) -> None:
    with pytest.raises(ValueError):
        parse_money(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("code", ["5093300964863", "5054913555671"])
def test_is_valid_gtin_true(code: str) -> None:
    assert is_valid_gtin(code) is True


@pytest.mark.parametrize("code", ["5093300964864", "50933OO964863", "12345678901", ""])
def test_is_valid_gtin_false(code: str) -> None:
    assert is_valid_gtin(code) is False
