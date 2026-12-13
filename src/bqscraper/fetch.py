"""Page fetchers. Every fetched page is kept in a WARC file so a run can be replayed offline."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Protocol

from warcio.archiveiterator import ArchiveIterator
from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from bqscraper import __version__

USER_AGENT = f"bqscraper/{__version__} (take-home exercise)"
TIMEOUT_SECONDS = 45


@dataclass(frozen=True)
class Page:
    url: str
    status: int
    body: bytes
    fetched_at: datetime
    warc_offset: int | None = None


class FetchError(RuntimeError):
    """The page could not be fetched (network error, timeout, or missing from a replay)."""


class Fetcher(Protocol):
    source: str
    warc_path: Path

    def fetch(self, url: str) -> Page: ...

    def close(self) -> None: ...


class WarcLog:
    """Append each response to a gzip-per-record WARC file and return its offset."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._handle = path.open("ab")
        self._writer = WARCWriter(self._handle, gzip=True)

    def write(self, url: str, status: int, content_type: str | None, body: bytes) -> int:
        offset = self._handle.tell()
        headers = [("Content-Length", str(len(body)))]
        if content_type:
            headers.append(("Content-Type", content_type))
        http_headers = StatusAndHeaders(str(status), headers, protocol="HTTP/1.1")
        record = self._writer.create_warc_record(
            url, "response", payload=BytesIO(body), http_headers=http_headers
        )
        self._writer.write_record(record)
        self._handle.flush()
        return offset

    def close(self) -> None:
        self._handle.close()


class _PacedFetcher:
    """Shared delay and WARC handling for live fetchers."""

    def __init__(self, warc_path: Path, delay_seconds: float) -> None:
        if delay_seconds < 1:
            raise ValueError("the delay between requests must be at least 1 second")
        self.warc_path = warc_path
        self.delay_seconds = delay_seconds
        self._warc = WarcLog(warc_path)
        self._last_request = 0.0

    def _wait(self) -> None:
        remaining = self._last_request + self.delay_seconds - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
        self._last_request = time.monotonic()

    def _record(self, url: str, status: int, headers: Mapping[str, str], body: bytes) -> Page:
        content_type = next((v for k, v in headers.items() if k.lower() == "content-type"), None)
        offset = self._warc.write(url, status, content_type, body)
        return Page(url, status, body, datetime.now(UTC), offset)

    def close(self) -> None:
        self._warc.close()


class BrowserFetcher(_PacedFetcher):
    """A visible Chrome window via Playwright that loads only the HTML document.

    B&Q refuses plain HTTP clients, so this is the path used for delivered data. The browser's
    own user agent and fingerprint are left unchanged: no stealth, no retries past a refusal.
    """

    source = "browser"

    def __init__(self, warc_path: Path, delay_seconds: float) -> None:
        super().__init__(warc_path, delay_seconds)
        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(channel="chrome", headless=False)
        self._page = self._browser.new_context().new_page()
        # One request per page: block scripts, images, styles and API calls.
        self._page.route(
            "**/*",
            lambda route: (
                route.continue_() if route.request.resource_type == "document" else route.abort()
            ),
        )

    def fetch(self, url: str) -> Page:
        from playwright.sync_api import Error as PlaywrightError

        self._wait()
        try:
            response = self._page.goto(
                url, wait_until="domcontentloaded", timeout=TIMEOUT_SECONDS * 1000
            )
            if response is None:
                raise FetchError(f"no response for {url}")
            return self._record(url, response.status, response.headers, response.body())
        except PlaywrightError as exc:
            raise FetchError(str(exc).splitlines()[0]) from exc

    def close(self) -> None:
        self._browser.close()
        self._playwright.stop()
        super().close()


class HttpFetcher(_PacedFetcher):
    """Scrapling's HTTP session with its browser impersonation switched off."""

    source = "http"

    def __init__(self, warc_path: Path, delay_seconds: float) -> None:
        super().__init__(warc_path, delay_seconds)
        from scrapling.fetchers import FetcherSession

        self._session: Any = FetcherSession(
            impersonate=None,
            stealthy_headers=False,
            retries=1,
            timeout=TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT},
        ).__enter__()

    def fetch(self, url: str) -> Page:
        self._wait()
        try:
            response = self._session.get(url)
        except Exception as exc:  # Scrapling wraps several transport libraries.
            raise FetchError(f"{type(exc).__name__}: {exc}") from exc
        return self._record(url, response.status, dict(response.headers), response.body)

    def close(self) -> None:
        self._session.__exit__(None, None, None)
        super().close()


class ReplayFetcher:
    """Serve pages from an existing WARC file instead of the network."""

    source = "replay"

    def __init__(self, warc_path: Path) -> None:
        self.warc_path = warc_path
        self._offsets: dict[str, int] = {}
        with warc_path.open("rb") as handle:
            records = ArchiveIterator(handle)
            for record in records:
                if record.rec_type == "response":
                    url = record.rec_headers.get_header("WARC-Target-URI")
                    # A URL fetched twice (a retry) is served from its latest capture.
                    self._offsets[url] = records.get_record_offset()

    def fetch(self, url: str) -> Page:
        offset = self._offsets.get(url)
        if offset is None:
            raise FetchError(f"{url} is not in {self.warc_path}")
        return read_warc_page(self.warc_path, offset)

    def close(self) -> None:
        pass


def read_warc_page(warc_path: Path, offset: int) -> Page:
    with warc_path.open("rb") as handle:
        handle.seek(offset)
        record = next(iter(ArchiveIterator(handle)), None)
        if record is None or record.rec_type != "response" or record.http_headers is None:
            raise FetchError(f"no HTTP response at WARC offset {offset} in {warc_path}")
        status = int(record.http_headers.get_statuscode())
        body = record.content_stream().read()
        url = record.rec_headers.get_header("WARC-Target-URI")
        fetched_at = datetime.fromisoformat(record.rec_headers.get_header("WARC-Date"))
    return Page(url, status, body, fetched_at, offset)
