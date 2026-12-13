import json
import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fixture_loader import load_fixture

from bqscraper.parse.turbostream import (
    Pending,
    TurboStreamError,
    decode,
    extract_router_state,
    pdp_attributes,
)

LIVE_FIXTURES = [
    "pdp_live_aggregateoffer_multi_seller",
    "pdp_live_basket_promotion",
    "pdp_live_first_party",
    "pdp_live_first_party_was_price",
    "pdp_live_id_not_gtin",
    "pdp_live_invalid_gtin",
    "pdp_live_mp_discount_active",
    "pdp_live_mp_discount_expired",
    "pdp_live_mp_was_price",
    "pdp_live_sold_out",
]


def _line(values: list[Any]) -> str:
    return json.dumps(values)


def _attributes(fixture: str) -> dict[str, Any]:
    attributes = pdp_attributes(extract_router_state(load_fixture(fixture)))
    assert attributes is not None
    return attributes


def test_objects_arrays_and_scalars() -> None:
    values = [
        {"_1": 2, "_3": 4, "_5": 6, "_7": 8},
        "name",
        "Planter",
        "count",
        3,
        "inner",
        {"_9": 10},
        "tags",
        [2, 11],
        "ok",
        True,
        "x",
    ]
    assert decode([_line(values)]) == {
        "name": "Planter",
        "count": 3,
        "inner": {"ok": True},
        "tags": ["Planter", "x"],
    }


def test_sentinels_and_hole() -> None:
    values = [[-1, -2, -3, -4, -5, -6, -7, 1], "end"]
    result = decode([_line(values)])
    assert result[0] is None
    assert math.isnan(result[1])
    assert result[2] == float("-inf")
    assert isinstance(result[3], Decimal)
    assert result[3] == 0
    assert result[3].is_signed()
    assert result[4] is None
    assert result[5] == float("inf")
    assert result[6] is None
    assert result[7] == "end"


def test_top_level_sentinel_line() -> None:
    assert decode(["-5"]) is None


def test_numbers_are_decimal_or_int_never_float() -> None:
    result = decode([_line([[1, 2]])[:-1] + ",8.74,6]"])
    assert result == [Decimal("8.74"), 6]
    assert type(result[0]) is Decimal
    assert type(result[1]) is int


def test_date_is_aware_utc_datetime() -> None:
    # flatten.ts writes dates as ["D", <epoch milliseconds>]
    result = decode([_line([["D", 1758754799000]])])
    assert result == datetime(2025, 9, 24, 22, 59, 59, tzinfo=UTC)
    assert result.tzinfo is not None


def test_other_typed_values() -> None:
    values = [
        [1, 2, 3, 4, 5, 8, 11, 13, 15],
        ["U", "https://www.diy.com/"],
        ["B", "12345678901234567890"],
        ["Y", "sym"],
        ["R", "^a+$", "gi"],
        ["S", 6, 7],
        "a",
        "b",
        ["M", 6, 9, 7, 10],
        1,
        2,
        ["N", {"_6": 12}],
        "n",
        ["E", "boom", "TypeError"],
        "unused",
        ["Z", 6],
    ]
    url, big, sym, pattern, as_set, as_map, null_obj, error, previous = decode([_line(values)])
    assert url == "https://www.diy.com/"
    assert big == 12345678901234567890
    assert sym == "sym"
    assert pattern == "^a+$"
    assert as_set == ["a", "b"]
    assert as_map == {"a": 1, "b": 2}
    assert null_obj == {"a": "n"}
    assert isinstance(error, TurboStreamError)
    assert str(error) == "boom"
    assert previous == "a"


def test_shared_index_is_same_object() -> None:
    values = [{"_1": 2, "_3": 2}, "a", {"_4": 5}, "b", "k", "v"]
    result = decode([_line(values)])
    assert result["a"] is result["b"]


def test_cyclic_object() -> None:
    values = [{"_1": 0, "_2": 3}, "self", "items", [0]]
    result = decode([_line(values)])
    assert result["self"] is result
    assert result["items"][0] is result


def test_unresolved_promise_is_pending() -> None:
    values = [{"_1": 2}, "later", ["P", 2]]
    assert decode([_line(values)]) == {"later": Pending(2)}


def test_promise_resolved_by_later_line() -> None:
    values = [{"_1": 2}, "later", ["P", 2]]
    result = decode([_line(values), 'P2:[{"_1":4},"done"]'])
    assert result == {"later": {"later": "done"}}


def test_promise_resolved_to_sentinel_and_previous_value() -> None:
    values = [[1, 2, 3], ["P", 1], ["P", 2], "shared"]
    result = decode([_line(values), "P1:-5", 'P2:[["Z",3]]'])
    assert result == [None, "shared", "shared"]


@pytest.mark.parametrize(
    "lines",
    [
        [_line([[0, 5]])],
        [_line([{"_9": 0}])],
        [_line([["Q", 1]])],
        [_line([[1.5]])],
        [_line([{"key": 0}])],
        ["[1,"],
        [""],
        ["[]"],
        [_line([["P", 0]]), "P7:[1]"],
        [_line([1]), "X1:[1]"],
    ],
)
def test_malformed_input_raises(lines: list[str]) -> None:
    with pytest.raises(TurboStreamError):
        decode(lines)


def test_deeply_nested_arrays_decode_without_recursion() -> None:
    depth = 5000
    values: list[Any] = [[i + 1] for i in range(depth)] + ["leaf"]
    node = decode([_line(values)])
    for _ in range(depth):
        assert isinstance(node, list)
        node = node[0]
    assert node == "leaf"


def test_extract_returns_none_without_enqueue() -> None:
    assert extract_router_state(load_fixture("refusal_503_maintenance")) is None


def test_extract_raises_on_malformed_payload() -> None:
    html = '<script>window.__reactRouterContext.streamController.enqueue("[1,");</script>'
    with pytest.raises(TurboStreamError):
        extract_router_state(html)


def test_extract_concatenates_chunks() -> None:
    html = (
        '<script>x.streamController.enqueue("[{\\"_1\\":2},");</script>'
        '<script>x.streamController.enqueue("\\"k\\",\\"v\\"]\\n");</script>'
    )
    assert extract_router_state(html) == {"k": "v"}


def test_live_marketplace_expired_discount() -> None:
    offer = _attributes("pdp_live_mp_discount_expired")["offers"][0]
    assert offer["price"] == 32
    assert offer["originPrice"] == 32
    assert offer["discountPrice"] == 26
    # The page carries discount dates as plain ISO strings, not turbo-stream "D" values.
    assert offer["discountEndDate"] == "2026-09-24T22:59:59Z"


def test_live_first_party_was_price() -> None:
    pricing = _attributes("pdp_live_first_party_was_price")["pricing"]
    assert pricing["wasPrice"]["amountIncTax"] == Decimal("8.74")
    assert pricing["currentPrice"]["amountIncTax"] == 6


def test_live_first_party() -> None:
    attributes = _attributes("pdp_live_first_party")
    # The page encodes first-party `offers` as UNDEFINED (-7), not as an empty array.
    assert "offers" in attributes
    assert attributes["offers"] is None
    assert attributes["sellerName"] == "B&Q"


@pytest.mark.parametrize("fixture", LIVE_FIXTURES)
def test_every_live_page_has_attributes_with_ean(fixture: str) -> None:
    assert "ean" in _attributes(fixture)


def test_common_crawl_discounted_offer() -> None:
    offers = _attributes("pdp_discounted")["offers"]
    assert any(
        o["originPrice"] == Decimal("97.99") and o["price"] == Decimal("72.99") for o in offers
    )


def test_pdp_attributes_missing_path() -> None:
    assert pdp_attributes(None) is None
    assert pdp_attributes({"loaderData": {"routes/pdp": {"product": {"attributes": []}}}}) is None
