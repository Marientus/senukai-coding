"""Contract tests for ``bqscraper.parse.offers.normalize_offers``.

The call is ``normalize_offers(jsonld_product, attributes)`` and returns
a result with ``offers: tuple[Offer, ...]``, ``primary: Offer | None``,
``is_available: bool | None``, ``promo_state: PromoState``, ``promo_label: str | None`` and
``issues: tuple[ExtractionIssue, ...]`` attributes. The model's price may be optional so a sold-out
observation can be retained without inventing a zero.
"""

from dataclasses import replace
from decimal import Decimal

from fixture_loader import load_fixture

from bqscraper.models import Availability, Channel, Offer, PromoState, SellerType
from bqscraper.parse.jsonld import JsonLdProduct, extract_jsonld
from bqscraper.parse.offers import normalize_offers
from bqscraper.parse.turbostream import extract_router_state, pdp_attributes


def _inputs(fixture: str) -> tuple[JsonLdProduct, dict[str, object] | None]:
    page = load_fixture(fixture)
    product = extract_jsonld(page.decode("utf-8")).product
    assert product is not None
    attributes = pdp_attributes(extract_router_state(page))
    return product, attributes


def _normalize(fixture: str):
    product, attributes = _inputs(fixture)
    return normalize_offers(product, attributes)


def test_aggregate_jsonld_preserves_every_seller_channel_offer() -> None:
    result = _normalize("pdp_live_aggregateoffer_multi_seller")

    assert len(result.offers) == 12
    assert result.issues == ()
    seller_channels = {(o.seller_name, o.channel) for o in result.offers}
    assert len(seller_channels) == 12
    assert {o.channel for o in result.offers} == {
        Channel.click_and_collect,
        Channel.in_store,
        Channel.home_delivery,
    }
    assert len({o.offer_key for o in result.offers}) == 12

    # Marketplace hydration adds seller ids to every JSON-LD channel row without duplicating it.
    by_seller = {o.seller_name: o.seller_id_or_url for o in result.offers}
    assert by_seller == {
        "World of Wallpaper": "2075",
        "Dangeos Decor Ltd": "4867",
        "Yes Online Limited": "3082",
        "Homespace Direct Ltd": "2522",
    }
    in_store = next(o for o in result.offers if o.channel == Channel.in_store)
    assert in_store.store_branch_code == "none"


def test_primary_prefers_home_delivery_and_availability_uses_all_offers() -> None:
    result = _normalize("pdp_live_aggregateoffer_multi_seller")

    assert result.primary is not None
    assert result.primary.channel == Channel.home_delivery
    assert result.is_available is True


def test_primary_is_the_featured_seller_not_the_cheapest_marketplace_offer() -> None:
    product, attributes = _inputs("pdp_live_aggregateoffer_multi_seller")
    assert attributes is not None
    priced = [offer for offer in product.offers if offer.price is not None]
    cheapest = min(priced, key=lambda offer: offer.price or Decimal(0))
    featured = max(priced, key=lambda offer: offer.price or Decimal(0))
    assert featured.price != cheapest.price

    result = normalize_offers(product, {**attributes, "sellerName": featured.seller_name})

    assert result.primary is not None
    assert result.primary.seller_name == featured.seller_name
    assert result.primary.price == featured.price
    assert result.primary.channel == Channel.home_delivery
    assert len(result.offers) == 12


def test_primary_falls_back_to_available_offer_without_home_delivery() -> None:
    product, attributes = _inputs("pdp_live_first_party")
    click_and_collect, in_store = product.offers[:2]
    product = replace(
        product,
        offers=(
            replace(click_and_collect, availability_raw="https://schema.org/OutOfStock"),
            replace(in_store, availability_raw="https://schema.org/InStock"),
        ),
    )

    result = normalize_offers(product, attributes)

    assert result.primary is not None
    assert result.primary.channel == Channel.in_store
    assert result.is_available is True


def test_primary_tie_break_is_stable_when_all_offers_are_negative() -> None:
    product, attributes = _inputs("pdp_live_first_party")
    product = replace(
        product,
        offers=tuple(
            replace(offer, availability_raw="https://schema.org/OutOfStock")
            for offer in product.offers[:2]
        ),
    )
    reversed_product = replace(product, offers=tuple(reversed(product.offers)))

    result = normalize_offers(product, attributes)
    reversed_result = normalize_offers(reversed_product, attributes)

    assert result.primary is not None
    assert reversed_result.primary is not None
    assert result.primary.offer_key == reversed_result.primary.offer_key
    assert result.is_available is False


def test_first_party_seller_and_prices_come_from_hydration() -> None:
    first_party = _normalize("pdp_live_first_party")
    assert len(first_party.offers) == 3
    assert {o.seller_name for o in first_party.offers} == {"B&Q"}
    assert {o.price for o in first_party.offers} == {Decimal("17")}
    assert first_party.seller_type == SellerType.first_party

    discounted = _normalize("pdp_live_first_party_was_price")
    assert len(discounted.offers) == 1
    assert discounted.offers[0].seller_name == "B&Q"
    assert discounted.offers[0].price == Decimal("6")
    assert discounted.offers[0].was_price == Decimal("8.74")


def test_marketplace_was_price_is_the_displayed_was_price_not_origin_price() -> None:
    # Active discount window with originPrice 19.99, but the page shows no "Was" line.
    active = _normalize("pdp_live_mp_discount_active")
    assert all(o.was_price is None for o in active.offers)
    assert active.seller_type == SellerType.marketplace

    # The page shows "Was £122.27" (offer wasPrice), not originPrice 139.99.
    shown = _normalize("pdp_live_mp_was_price")
    assert {o.was_price for o in shown.offers} == {Decimal("122.27")}

    expired = _normalize("pdp_live_mp_discount_expired")
    assert {o.price for o in expired.offers} == {Decimal("32")}
    assert all(o.was_price is None for o in expired.offers)


def test_equal_origin_and_current_price_is_not_a_discount() -> None:
    result = _normalize("pdp_live_aggregateoffer_multi_seller")
    seller_offers = [offer for offer in result.offers if offer.seller_name == "World of Wallpaper"]

    assert seller_offers
    assert all(offer.was_price is None for offer in seller_offers)


def test_promotion_and_merchandising_labels_are_merged_in_result_metadata() -> None:
    result = _normalize("pdp_live_basket_promotion")

    assert result.promo_state == PromoState.shown
    assert result.promo_label is not None
    assert "Spend more, save more" in result.promo_label
    assert "Offer" in result.promo_label


def test_checked_absence_of_promotion_is_not_unknown() -> None:
    product, attributes = _inputs("pdp_live_first_party")
    assert attributes is not None
    state = dict(attributes)
    state["promotion"] = None
    state["merchandisingTag"] = None
    state["merchandisingTags"] = []

    result = normalize_offers(product, state)

    assert result.promo_state == PromoState.no_promo
    assert result.promo_label is None


def test_unknown_availability_stays_unknown_and_availability_is_tristate() -> None:
    product, attributes = _inputs("pdp_live_first_party")
    unknown, known_negative = product.offers[:2]
    product = replace(
        product,
        offers=(
            replace(unknown, availability_raw="https://schema.org/Unspecified"),
            replace(known_negative, availability_raw="https://schema.org/OutOfStock"),
        ),
    )
    assert attributes is not None
    state = dict(attributes)
    state["productStatus"] = "NotForSale"
    state["purchasable"] = False

    result = normalize_offers(product, state)

    assert result.is_available is None
    assert {offer.availability for offer in result.offers} == {
        Availability.unknown,
        Availability.out_of_stock,
    }


def test_unpriced_sold_out_offer_is_preserved_without_zero_price() -> None:
    product, attributes = _inputs("pdp_live_sold_out")

    result = normalize_offers(product, attributes)

    assert len(result.offers) == 1
    assert result.offers[0].price is None
    assert result.offers[0].availability == Availability.out_of_stock
    assert result.offers[0].availability_raw == "https://schema.org/SoldOut"
    assert result.is_available is False


def test_offer_key_is_deterministic_and_independent_of_input_order() -> None:
    product, attributes = _inputs("pdp_live_aggregateoffer_multi_seller")
    reversed_product = replace(product, offers=tuple(reversed(product.offers)))

    result = normalize_offers(product, attributes)
    reversed_result = normalize_offers(reversed_product, attributes)

    def key_by_seller_channel(offers: tuple[Offer, ...]) -> dict[tuple[str | None, Channel], str]:
        return {(offer.seller_name, offer.channel): offer.offer_key for offer in offers}

    assert key_by_seller_channel(result.offers) == key_by_seller_channel(reversed_result.offers)
    assert result.offers == normalize_offers(product, attributes).offers


def test_store_branch_is_preserved_in_offer_identity() -> None:
    product, attributes = _inputs("pdp_live_aggregateoffer_multi_seller")
    offer = product.offers[0]
    product = replace(
        product,
        offers=(replace(offer, store_branch_code="branch-17"),),
    )

    result = normalize_offers(product, attributes)

    assert result.offers[0].store_branch_code == "branch-17"
    assert "|branch-17|" in result.offers[0].offer_key


def test_only_identical_source_offers_are_deduplicated_with_audit_evidence() -> None:
    product, attributes = _inputs("pdp_live_first_party")
    offer = product.offers[0]
    baseline = normalize_offers(product, attributes)
    repeated = normalize_offers(replace(product, offers=(*product.offers, offer)), attributes)

    assert repeated.offers == baseline.offers
    assert any(issue.code == "duplicate_source_offer_removed" for issue in repeated.issues)

    conflicting = normalize_offers(
        replace(product, offers=(offer, replace(offer, price=Decimal("99")))),
        attributes,
    )
    assert len(conflicting.offers) == 2
    assert any(issue.code == "duplicate_offer_key" for issue in conflicting.issues)
