import pytest

from bqscraper.robots import ROBOTS_AGENT, robots_can_fetch

ORIGIN = "https://www.diy.com"
CATEGORY = f"{ORIGIN}/heating-plumbing-cooling/air-treatment/cooling.cat"


def test_real_robots_policy_for_category_pagination(fixture_bytes) -> None:
    robots_txt = fixture_bytes("robots_txt").decode("utf-8")

    for url in (
        CATEGORY,
        f"{CATEGORY}?page=2",
        f"{CATEGORY}?page=10",
        f"{CATEGORY}?page=11",
    ):
        assert robots_can_fetch(robots_txt, url, status_code=200, user_agent=ROBOTS_AGENT)

    for url in (
        f"{CATEGORY}?page=1",
        f"{CATEGORY}?page=1&sort=price",
        f"{CATEGORY}?sort=price&page=1",
    ):
        assert not robots_can_fetch(robots_txt, url, status_code=200, user_agent=ROBOTS_AGENT)


def test_yandex_group_disallows_category(fixture_bytes) -> None:
    robots_txt = fixture_bytes("robots_txt").decode("utf-8")

    assert not robots_can_fetch(robots_txt, CATEGORY, status_code=200, user_agent="Yandex")


@pytest.mark.parametrize("status_code", [100, 199, 300, 399, 400, 404, 503, 599])
def test_non_2xx_response_denies_fetch(fixture_bytes, status_code: int) -> None:
    robots_txt = fixture_bytes("robots_txt").decode("utf-8")

    assert not robots_can_fetch(robots_txt, CATEGORY, status_code=status_code)


def test_unavailable_body_denies_fetch() -> None:
    assert not robots_can_fetch(None, CATEGORY, status_code=200)


def test_unknown_status_denies_fetch(fixture_bytes) -> None:
    robots_txt = fixture_bytes("robots_txt").decode("utf-8")

    assert not robots_can_fetch(robots_txt, CATEGORY, status_code=None)


def test_empty_successful_robots_body_allows_fetch() -> None:
    assert robots_can_fetch("", CATEGORY, status_code=200)
