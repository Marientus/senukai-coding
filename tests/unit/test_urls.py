import pytest

from bqscraper.urls import canonicalize_url

ORIGIN = "https://www.diy.com"


def test_product_slugs_share_a_key_without_losing_leading_zeroes() -> None:
    first = canonicalize_url(f"{ORIGIN}/departments/old/00123_BQ.prd?utm_source=email#details")
    second = canonicalize_url(f"{ORIGIN}/departments/new/00123_BQ.prd")

    assert first.url == f"{ORIGIN}/departments/old/00123_BQ.prd"
    assert first.key == second.key == "00123"
    assert first.product_id == "00123"


def test_category_preserves_pagination_and_other_non_tracking_parameters() -> None:
    category = f"{ORIGIN}/heating-plumbing-cooling/air-treatment/cooling.cat"
    listing = canonicalize_url(f"{category}?page=10&gclid=ad&sort=price#products")

    assert listing.url == f"{category}?page=10&sort=price"
    assert listing.key != canonicalize_url(category).key
    assert listing.product_id is None


@pytest.mark.parametrize(
    "url",
    [
        "https://www.diy.com.example/departments/item/123_BQ.prd",
        "https://user@www.diy.com/departments/item/123_BQ.prd",
        "https://www.diy.com:8443/departments/item/123_BQ.prd",
        "http://www.diy.com/departments/item/123_BQ.prd",
        f"{ORIGIN}/search?page=2",
        f"{ORIGIN}/departments/../item/123_BQ.prd",
        f"{ORIGIN}/doors%2Freviews.cat",
    ],
)
def test_rejects_urls_outside_crawl_scope(url: str) -> None:
    with pytest.raises(ValueError):
        canonicalize_url(url)
