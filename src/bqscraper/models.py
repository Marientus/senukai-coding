"""Typed domain models shared by parsers, checks and repositories."""

from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from bqscraper.values import is_valid_gtin, parse_money

_CURRENCY_PATTERN = r"^[A-Z]{3}$"


class PromoState(StrEnum):
    shown = "shown"
    no_promo = "no_promo"
    unknown = "unknown"


class SellerType(StrEnum):
    first_party = "first_party"
    marketplace = "marketplace"
    unknown = "unknown"


class Channel(StrEnum):
    home_delivery = "home_delivery"
    click_and_collect = "click_and_collect"
    in_store = "in_store"
    unknown = "unknown"


class Availability(StrEnum):
    in_stock = "in_stock"
    out_of_stock = "out_of_stock"
    limited = "limited"
    preorder = "preorder"
    unknown = "unknown"


class Outcome(StrEnum):
    ok = "ok"
    refused = "refused"
    transient = "transient"
    not_found = "not_found"
    parse_failed = "parse_failed"
    validation_rejected = "validation_rejected"
    skipped_robots = "skipped_robots"


class FieldSource(StrEnum):
    jsonld = "jsonld"
    hydration = "hydration"
    css = "css"
    css_adaptive = "css_adaptive"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _money_or_none(value: object) -> object:
    if value is None:
        return None
    return parse_money(value)  # type: ignore[arg-type]


class ExtractionIssue(_Frozen):
    field: str
    code: str
    detail: str


class Offer(_Frozen):
    offer_key: str = Field(min_length=1)
    channel: Channel
    channel_raw: str | None
    seller_name: str | None
    seller_id_or_url: str | None
    store_branch_code: str | None
    price: Decimal | None
    currency: str = Field(pattern=_CURRENCY_PATTERN)
    availability: Availability
    availability_raw: str | None
    was_price: Decimal | None
    promo_state: PromoState = PromoState.unknown
    promo_label: str | None = None

    @field_validator("price", "was_price", mode="before")
    @classmethod
    def _parse_money(cls, value: object) -> object:
        return _money_or_none(value)


class ProductRecord(_Frozen):
    retailer_product_id: str = Field(min_length=1)
    url: str
    name: str | None = None
    brand: str | None = None
    description: str | None = None
    ean: str | None = Field(default=None, pattern=r"^[0-9]+$")
    category_path: tuple[str, ...] = ()
    image_url: str | None = None
    offers: tuple[Offer, ...] = ()
    price: Decimal | None = None
    currency: str | None = Field(default=None, pattern=_CURRENCY_PATTERN)
    was_price: Decimal | None = None
    promo_state: PromoState = PromoState.unknown
    promo_label: str | None = None
    seller_name: str | None = None
    seller_type: SellerType = SellerType.unknown
    is_available: bool | None = None
    attributes: dict[str, str] = Field(default_factory=dict)
    field_sources: dict[str, FieldSource] = Field(default_factory=dict)
    issues: tuple[ExtractionIssue, ...] = ()

    @field_validator("price", "was_price", mode="before")
    @classmethod
    def _parse_money(cls, value: object) -> object:
        return _money_or_none(value)

    @property
    def ean_valid(self) -> bool | None:
        if self.ean is None:
            return None
        return is_valid_gtin(self.ean)
