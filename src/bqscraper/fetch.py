"""Honest Scrapling HTTP fetching with explicit redirect and origin controls."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from scrapling.fetchers import FetcherSession

from bqscraper.db.origin_limiter import OriginPermit, PermitLostError
from bqscraper.urls import canonicalize_url

MAX_REDIRECTS = 3
REQUEST_TIMEOUT_SECONDS = 30
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SAFE_HEADERS = {
    "content-type": "Content-Type",
    "etag": "ETag",
    "last-modified": "Last-Modified",
    "retry-after": "Retry-After",
}


class FetchError(RuntimeError):
    """A request could not be completed under the configured fetch policy."""


class FetchPolicyError(FetchError):
    """The requested URL is outside the configured crawl scope."""


class RedirectRejectedError(FetchError):
    """A redirect targets a URL outside the allowed crawl scope."""


class RedirectLoopError(FetchError):
    """The origin returned a redirect loop."""


class TooManyRedirectsError(FetchError):
    """The response chain exceeded the configured redirect limit."""


class OriginPermitUnavailableError(FetchError):
    """No origin permit is currently available."""


class FixtureNotFoundError(FetchError):
    """The requested URL is absent from the fixture fetcher."""


@dataclass(frozen=True)
class FetchResult:
    requested_url: str
    final_url: str
    status: int
    headers: Mapping[str, str]
    body: bytes
    redirect_count: int = 0


class PageFetcher(Protocol):
    def fetch(self, url: str) -> FetchResult: ...


class FetchClient:
    """Perform manual, same-scope redirects, reserving a permit for every request."""

    def __init__(
        self,
        reserve_permit: Callable[[str], OriginPermit | None],
        release_permit: Callable[[OriginPermit], bool],
        *,
        user_agent: str,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("user_agent cannot be empty")
        self._reserve_permit = reserve_permit
        self._release_permit = release_permit
        self._headers = {"User-Agent": user_agent}
        self._sleep = sleep

    def fetch(self, url: str) -> FetchResult:
        try:
            requested_url = _canonical_fetch_url(url)
        except ValueError as exc:
            raise FetchPolicyError(f"URL is outside the crawl scope: {url}") from exc

        current_url = requested_url
        visited = {current_url}
        redirects = 0
        with FetcherSession(
            impersonate=None,
            stealthy_headers=False,
            retries=1,
            follow_redirects=False,
            max_redirects=MAX_REDIRECTS,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=self._headers,
        ) as session:
            while True:
                origin = _origin(current_url)
                permit = self._reserve_permit(origin)
                if permit is None:
                    raise OriginPermitUnavailableError(
                        f"no request permit is available for {origin}"
                    )
                try:
                    wait_seconds = (permit.not_before - datetime.now(UTC)).total_seconds()
                    if wait_seconds > 0:
                        self._sleep(wait_seconds)
                    response = session.get(
                        current_url,
                        headers=self._headers,
                        timeout=REQUEST_TIMEOUT_SECONDS,
                        retries=1,
                        follow_redirects=False,
                        impersonate=None,
                        stealthy_headers=False,
                    )
                finally:
                    if not self._release_permit(permit):
                        raise PermitLostError(
                            f"request permit for {origin} was lost before release"
                        )
                location = _header(response.headers, "location")
                if response.status not in _REDIRECT_STATUSES or not location:
                    return FetchResult(
                        requested_url=requested_url,
                        final_url=current_url,
                        status=response.status,
                        headers=_safe_headers(response.headers),
                        body=_response_body(response.body),
                        redirect_count=redirects,
                    )

                if redirects >= MAX_REDIRECTS:
                    raise TooManyRedirectsError(
                        f"more than {MAX_REDIRECTS} redirects while fetching {requested_url}"
                    )
                target = urljoin(current_url, location)
                try:
                    target = _canonical_fetch_url(target)
                except ValueError as exc:
                    raise RedirectRejectedError(
                        f"redirect target is outside the crawl scope: {target}"
                    ) from exc
                if target in visited:
                    raise RedirectLoopError(f"redirect loop while fetching {requested_url}")
                visited.add(target)
                current_url = target
                redirects += 1


class FixtureFetcher:
    """Return saved response records without opening a network connection."""

    def __init__(self, responses: Mapping[str, FetchResult]) -> None:
        self._responses = {_canonical_fetch_url(url): result for url, result in responses.items()}
        self.requested_urls: list[str] = []

    def fetch(self, url: str) -> FetchResult:
        try:
            canonical_url = _canonical_fetch_url(url)
        except ValueError as exc:
            raise FetchPolicyError(f"URL is outside the crawl scope: {url}") from exc
        try:
            result = self._responses[canonical_url]
        except KeyError as exc:
            raise FixtureNotFoundError(f"no fixture response for {canonical_url}") from exc
        self.requested_urls.append(canonical_url)
        return result


def _canonical_fetch_url(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme.lower() == "https"
        and parts.netloc.lower() in {"www.diy.com", "www.diy.com:443"}
        and parts.path == "/robots.txt"
        and not parts.query
        and not parts.fragment
    ):
        return "https://www.diy.com/robots.txt"
    return canonicalize_url(url).url


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _header(headers: Mapping[str, str], name: str) -> str | None:
    lowered_name = name.lower()
    return next((value for key, value in headers.items() if key.lower() == lowered_name), None)


def _safe_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        _SAFE_HEADERS[key.lower()]: value
        for key, value in headers.items()
        if key.lower() in _SAFE_HEADERS
    }


def _response_body(body: bytes) -> bytes:
    if not isinstance(body, bytes):
        raise TypeError("fetcher response body must be bytes")
    return body
