from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

import bqscraper.fetch as fetch_module
from bqscraper.db.origin_limiter import OriginPermit
from bqscraper.fetch import (
    FetchClient,
    FetchPolicyError,
    FetchResult,
    FixtureFetcher,
    FixtureNotFoundError,
    RedirectRejectedError,
    TooManyRedirectsError,
)

PRODUCT_URL = "https://www.diy.com/departments/doors/12345_BQ.prd"


@dataclass(frozen=True)
class FakeResponse:
    status: int
    headers: dict[str, str]
    body: bytes


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.requests: list[tuple[str, dict[str, object]]] = []

    def get(self, url: str, **kwargs: object) -> FakeResponse:
        self.requests.append((url, kwargs))
        return self.responses.pop(0)


class FakeSessionContext:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    def __enter__(self) -> FakeSession:
        return self.session

    def __exit__(self, *args: object) -> bool:
        return False


class FakeSessionFactory:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self.session = FakeSession(responses)
        self.settings: dict[str, object] | None = None

    def __call__(self, **settings: object) -> FakeSessionContext:
        self.settings = settings
        return FakeSessionContext(self.session)


def _client(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[FakeResponse],
    *,
    reserved: list[str] | None = None,
    released: list[OriginPermit] | None = None,
) -> tuple[FetchClient, FakeSessionFactory]:
    factory = FakeSessionFactory(responses)
    monkeypatch.setattr(fetch_module, "FetcherSession", factory)
    reserved_origins = reserved if reserved is not None else []
    released_permits = released if released is not None else []

    def reserve(origin: str) -> OriginPermit:
        reserved_origins.append(origin)
        now = datetime.now(UTC)
        return OriginPermit(
            origin=origin,
            slot=0,
            lease_token=uuid4(),
            lease_expires_at=now + timedelta(minutes=2),
            not_before=now - timedelta(seconds=1),
        )

    def release(permit: OriginPermit) -> bool:
        released_permits.append(permit)
        return True

    return (
        FetchClient(
            reserve,
            release,
            user_agent="BqScraperTest/0.1 (contact: test@example.invalid)",
            sleep=lambda _: None,
        ),
        factory,
    )


def test_fetcher_uses_honest_scrapling_settings_and_safe_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, factory = _client(
        monkeypatch,
        [
            FakeResponse(
                200,
                {
                    "Content-Type": "text/html",
                    "ETag": '"abc"',
                    "Set-Cookie": "session=secret",
                    "Authorization": "secret",
                },
                b"<html>product</html>",
            )
        ],
    )

    result = client.fetch(PRODUCT_URL)

    assert factory.settings is not None
    assert factory.settings["impersonate"] is None
    assert factory.settings["stealthy_headers"] is False
    assert factory.settings["retries"] == 1
    assert factory.settings["follow_redirects"] is False
    assert factory.settings["headers"] == {
        "User-Agent": "BqScraperTest/0.1 (contact: test@example.invalid)"
    }
    assert not hasattr(fetch_module, "StealthyFetcher")
    assert result.body == b"<html>product</html>"
    assert result.headers == {"Content-Type": "text/html", "ETag": '"abc"'}
    request_settings = factory.session.requests[0][1]
    assert request_settings["follow_redirects"] is False
    assert request_settings["impersonate"] is None
    assert "referer" not in request_settings.get("headers", {})


def test_each_same_origin_redirect_hop_uses_a_permit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserved: list[str] = []
    released: list[OriginPermit] = []
    client, factory = _client(
        monkeypatch,
        [
            FakeResponse(301, {"Location": "/departments/windows/12345_BQ.prd?utm_source=x"}, b""),
            FakeResponse(200, {"Content-Type": "text/html"}, b"product"),
        ],
        reserved=reserved,
        released=released,
    )

    result = client.fetch(PRODUCT_URL)

    assert [url for url, _ in factory.session.requests] == [
        PRODUCT_URL,
        "https://www.diy.com/departments/windows/12345_BQ.prd",
    ]
    assert reserved == ["https://www.diy.com", "https://www.diy.com"]
    assert len(released) == 2
    assert result.redirect_count == 1
    assert result.final_url == "https://www.diy.com/departments/windows/12345_BQ.prd"


def test_offsite_redirect_is_rejected_before_another_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserved: list[str] = []
    client, factory = _client(
        monkeypatch,
        [FakeResponse(302, {"Location": "https://example.com/product"}, b"")],
        reserved=reserved,
    )

    with pytest.raises(RedirectRejectedError):
        client.fetch(PRODUCT_URL)

    assert len(factory.session.requests) == 1
    assert len(reserved) == 1


def test_more_than_three_redirect_hops_are_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    responses = [
        FakeResponse(
            302,
            {"Location": f"/departments/doors/12345_BQ.prd?step={step}"},
            b"",
        )
        for step in range(4)
    ]
    client, factory = _client(monkeypatch, responses)

    with pytest.raises(TooManyRedirectsError):
        client.fetch(PRODUCT_URL)

    assert len(factory.session.requests) == 4


def test_robots_txt_is_an_explicitly_allowed_same_origin_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, factory = _client(monkeypatch, [FakeResponse(200, {}, b"User-agent: *")])

    result = client.fetch("https://www.diy.com/robots.txt")

    assert factory.session.requests[0][0] == "https://www.diy.com/robots.txt"
    assert result.final_url == "https://www.diy.com/robots.txt"


def test_out_of_scope_initial_url_is_rejected_before_reserving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reserved: list[str] = []
    client, factory = _client(monkeypatch, [], reserved=reserved)

    with pytest.raises(FetchPolicyError):
        client.fetch("https://example.com/product")

    assert reserved == []
    assert factory.session.requests == []


def test_permit_is_released_when_the_http_request_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[OriginPermit] = []
    client, factory = _client(monkeypatch, [], released=released)

    def fail_request(url: str, **kwargs: object) -> FakeResponse:
        raise OSError("simulated connection failure")

    factory.session.get = fail_request
    with pytest.raises(OSError, match="connection failure"):
        client.fetch(PRODUCT_URL)

    assert len(released) == 1


def test_fixture_fetcher_returns_saved_results_without_network() -> None:
    result = FetchResult(
        requested_url=PRODUCT_URL,
        final_url=PRODUCT_URL,
        status=200,
        headers={"Content-Type": "text/html"},
        body=b"saved product",
    )
    fetcher = FixtureFetcher({PRODUCT_URL: result})

    assert fetcher.fetch(PRODUCT_URL) is result
    assert fetcher.requested_urls == [PRODUCT_URL]
    with pytest.raises(FixtureNotFoundError):
        fetcher.fetch("https://www.diy.com/departments/windows/67890_BQ.prd")
