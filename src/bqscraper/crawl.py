"""The crawl: robots.txt, category pages, then one observation per discovered product."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from bqscraper import __version__
from bqscraper.fetch import Fetcher, FetchError, Page
from bqscraper.models import ProductRecord
from bqscraper.parse.listing import parse_listing
from bqscraper.parse.product import ProductParseError, parse_product
from bqscraper.refusals import is_refusal
from bqscraper.robots import robots_can_fetch
from bqscraper.urls import canonicalize_url

log = logging.getLogger(__name__)

ROBOTS_URL = "https://www.diy.com/robots.txt"
PARSER_VERSION = f"bqscraper-{__version__}"
MAX_CATEGORY_PAGES = 200
MAX_CONSECUTIVE_ERRORS = 3


class CrawlStopped(RuntimeError):
    """The site refused us or kept failing; the run is marked failed and nothing is retried."""


def retailer_id(connection: Connection[Any]) -> int:
    row = connection.execute(
        """
        INSERT INTO retailer (code, name, base_url) VALUES ('bq', 'B&Q', 'https://www.diy.com')
        ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name
        RETURNING id
        """
    ).fetchone()
    assert row is not None
    return int(row[0])


def crawl(connection: Connection[Any], fetcher: Fetcher, category_urls: list[str]) -> UUID:
    """Run one crawl and leave it 'collected' (ready for the health gate) or 'failed'."""
    scope = sorted({canonicalize_url(url).url for url in category_urls})
    row = connection.execute(
        """
        INSERT INTO scrape_run (retailer_id, scope, source, warc_path, parser_version)
        VALUES (%s, %s, %s, %s, %s) RETURNING id
        """,
        (retailer_id(connection), scope, fetcher.source, str(fetcher.warc_path), PARSER_VERSION),
    ).fetchone()
    assert row is not None
    run_id: UUID = row[0]
    connection.commit()
    log.info("run %s started for %d categories", run_id, len(scope))

    try:
        _Crawl(connection, fetcher, run_id).run(scope)
    except CrawlStopped as exc:
        connection.rollback()
        _finish(connection, run_id, "failed", str(exc))
        log.warning("run %s stopped: %s", run_id, exc)
    else:
        _finish(connection, run_id, "collected", None)
    return run_id


def _finish(connection: Connection[Any], run_id: UUID, status: str, error: str | None) -> None:
    connection.execute(
        "UPDATE scrape_run SET status = %s, error = %s, finished_at = now() WHERE id = %s",
        (status, error, run_id),
    )
    connection.commit()


class _Crawl:
    def __init__(self, connection: Connection[Any], fetcher: Fetcher, run_id: UUID) -> None:
        self.connection = connection
        self.fetcher = fetcher
        self.run_id = run_id
        self.robots_txt = ""
        self.consecutive_errors = 0

    def run(self, scope: list[str]) -> None:
        robots = self._fetch(ROBOTS_URL)
        if robots is None or robots.status != 200:
            raise CrawlStopped("robots.txt could not be read; not crawling without it")
        self.robots_txt = robots.body.decode("utf-8", errors="replace")

        products: dict[str, tuple[str, list[str]]] = {}
        for url in scope:
            category = self._walk_category(url)
            self._save_category(category)
            for product_id, product_url in category.product_ids_and_urls:
                products.setdefault(product_id, (product_url, []))[1].append(url)
        self.connection.commit()
        log.info("discovered %d products", len(products))

        for count, (product_id, (product_url, categories)) in enumerate(products.items(), 1):
            self._observe(product_id, product_url, categories)
            self.connection.commit()
            if count % 100 == 0:
                log.info("observed %d/%d products", count, len(products))

    def _allowed(self, url: str) -> bool:
        return robots_can_fetch(self.robots_txt, url, status_code=200)

    def _fetch(self, url: str) -> Page | None:
        """Fetch a page; return None for a network error. Stop the run on a refusal."""
        try:
            page = self.fetcher.fetch(url)
        except FetchError as exc:
            log.warning("fetch failed for %s: %s", url, exc)
            self._count_error()
            return None
        if is_refusal(page.status, page.body):
            raise CrawlStopped(f"refused with HTTP {page.status} at {url}")
        if page.status >= 500:
            self._count_error()
        else:
            self.consecutive_errors = 0
        return page

    def _count_error(self) -> None:
        self.consecutive_errors += 1
        if self.consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            raise CrawlStopped(f"{MAX_CONSECUTIVE_ERRORS} failed requests in a row")

    def _walk_category(self, url: str) -> _CategoryWalk:
        name = urlsplit(url).path.rsplit("/", 1)[-1].removesuffix(".cat")
        walk = _CategoryWalk(url=url, name=name)
        next_url: str | None = url
        seen_pages: set[str] = set()
        while next_url is not None:
            if next_url in seen_pages or walk.pages >= MAX_CATEGORY_PAGES:
                walk.stop_reason = "pagination_loop"
                return walk
            seen_pages.add(next_url)
            if not self._allowed(next_url):
                walk.stop_reason = "robots_disallowed"
                return walk
            page = self._fetch(next_url)
            if page is None or page.status != 200:
                walk.stop_reason = f"http_{page.status}" if page else "fetch_failed"
                return walk
            listing = parse_listing(page.body, next_url)
            walk.pages += 1
            if walk.advertised_total is None:
                walk.advertised_total = listing.advertised_total
            for product_url in listing.product_urls:
                crawl_url = canonicalize_url(product_url)
                if not crawl_url.product_id:
                    continue
                if crawl_url.product_id in walk.seen:
                    walk.repeated += 1
                else:
                    walk.seen.add(crawl_url.product_id)
                    walk.product_ids_and_urls.append((crawl_url.product_id, crawl_url.url))
            if listing.terminal_evidence is not None:
                break
            next_url = (
                canonicalize_url(listing.next_page_url).url if listing.next_page_url else None
            )
        walk.complete = True
        walk.stop_reason = "last_page"
        return walk

    def _save_category(self, walk: _CategoryWalk) -> None:
        self.connection.execute(
            """
            INSERT INTO run_category (run_id, url, name, advertised_total, discovered, repeated,
                                      pages, complete, stop_reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                self.run_id,
                walk.url,
                walk.name,
                walk.advertised_total,
                len(walk.product_ids_and_urls),
                walk.repeated,
                walk.pages,
                walk.complete,
                walk.stop_reason,
            ),
        )

    def _observe(self, product_id: str, url: str, categories: list[str]) -> None:
        record: ProductRecord | None = None
        page: Page | None = None
        if not self._allowed(url):
            outcome = "skipped_robots"
        else:
            page = self._fetch(url)
            if page is None or (page.status >= 300 and page.status not in (404, 410)):
                outcome = "fetch_failed"
            elif page.status in (404, 410):
                outcome = "not_found"
            else:
                try:
                    record = parse_product(page.body, url)
                    outcome = "ok"
                except (ProductParseError, ValidationError) as exc:
                    log.warning("could not parse %s: %s", url, exc)
                    outcome = "parse_failed"
        self._save_observation(product_id, url, categories, outcome, page, record)

    def _save_observation(
        self,
        product_id: str,
        url: str,
        categories: list[str],
        outcome: str,
        page: Page | None,
        record: ProductRecord | None,
    ) -> None:
        row = self.connection.execute(
            """
            INSERT INTO product (retailer_id, retailer_product_id, first_seen_run_id)
            SELECT retailer_id, %s, id FROM scrape_run WHERE id = %s
            ON CONFLICT (retailer_id, retailer_product_id)
                DO UPDATE SET retailer_product_id = EXCLUDED.retailer_product_id
            RETURNING id
            """,
            (product_id, self.run_id),
        ).fetchone()
        assert row is not None
        values: dict[str, Any] = {
            "run_id": self.run_id,
            "product_id": row[0],
            "categories": categories,
            "outcome": outcome,
            "http_status": page.status if page else None,
            "checked_at": page.fetched_at if page else datetime.now(UTC),
            "warc_offset": page.warc_offset if page else None,
            "product_url": url,
        }
        if record is not None:
            values.update(
                name=record.name,
                brand=record.brand,
                ean=record.ean,
                price=record.price,
                currency=record.currency,
                was_price=record.was_price,
                promo_state=record.promo_state.value,
                promo_label=record.promo_label,
                category_path=list(record.category_path),
                seller_name=record.seller_name,
                seller_type=record.seller_type.value,
                is_available=record.is_available,
                product_url=record.url,
                image_url=record.image_url,
                offers=Jsonb([offer.model_dump(mode="json") for offer in record.offers]),
                attributes=Jsonb(record.attributes),
                field_sources=Jsonb({k: v.value for k, v in record.field_sources.items()}),
                issues=Jsonb([issue.model_dump(mode="json") for issue in record.issues]),
            )
        columns = ", ".join(values)
        placeholders = ", ".join(f"%({name})s" for name in values)
        self.connection.execute(
            f"INSERT INTO observation ({columns}) VALUES ({placeholders})",
            values,
        )


@dataclass
class _CategoryWalk:
    url: str
    name: str
    advertised_total: int | None = None
    pages: int = 0
    repeated: int = 0
    complete: bool = False
    stop_reason: str | None = None
    seen: set[str] = field(default_factory=set)
    product_ids_and_urls: list[tuple[str, str]] = field(default_factory=list)
