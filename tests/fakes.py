"""Shared fakes: a fetcher that serves fixture pages and an OpenAI-shaped client."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fixture_loader import fixture_meta, load_fixture

from bqscraper.fetch import FetchError, Page, WarcLog

CATEGORY = "https://www.diy.com/test/widgets.cat"
PDP_FIXTURES = ("pdp_live_first_party", "pdp_live_mp_was_price", "pdp_live_sold_out")


def listing_html(product_urls: list[str], shown: int, total: int, next_page: str | None) -> str:
    links = "".join(f'<a href="{url}">product</a>' for url in product_urls)
    pager = f'<a href="{next_page}">Next</a>' if next_page else ""
    return f"<html><body><p>Showing {shown} of {total} products</p>{links}{pager}</body></html>"


def fixture_site() -> dict[str, tuple[int, bytes]]:
    """A three-product category over two listing pages, built from saved B&Q pages."""
    urls = [fixture_meta(name)["url"] for name in PDP_FIXTURES]
    pages = {
        "https://www.diy.com/robots.txt": (200, load_fixture("robots_txt")),
        CATEGORY: (200, listing_html(urls[:2], 2, 3, f"{CATEGORY}?page=2").encode()),
        f"{CATEGORY}?page=2": (200, listing_html(urls[2:], 3, 3, None).encode()),
    }
    pages.update(
        {url: (200, load_fixture(name)) for url, name in zip(urls, PDP_FIXTURES, strict=True)}
    )
    return pages


@dataclass
class FakeFetcher:
    """Serves a dict of URL -> (status, body) and records every page in a real WARC."""

    pages: dict[str, tuple[int, bytes]]
    warc_path: Path
    source: str = "http"
    requested: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._warc = WarcLog(self.warc_path)

    def fetch(self, url: str) -> Page:
        self.requested.append(url)
        if url not in self.pages:
            raise FetchError(f"no page for {url}")
        status, body = self.pages[url]
        offset = self._warc.write(url, status, "text/html", body)
        return Page(url, status, body, datetime(2026, 5, 1, tzinfo=UTC), offset)

    def close(self) -> None:
        self._warc.close()


@dataclass
class FakeResponse:
    output_parsed: Any
    output: list[Any] = field(default_factory=list)
    usage: Any = None


class FakeClient:
    """Mimics client.responses.parse(...) and records each request."""

    def __init__(self, build: Any) -> None:
        self.build = build
        self.requests: list[dict[str, Any]] = []
        self.responses = self

    def parse(self, **kwargs: Any) -> FakeResponse:
        self.requests.append(kwargs)
        return FakeResponse(self.build(kwargs))
