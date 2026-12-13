"""Coordinate a live category crawl using the normal Scrapling fetch and worker path."""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import UUID

from protego import Protego
from psycopg import Connection
from psycopg.pq import TransactionStatus

from bqscraper import __version__
from bqscraper.coordinator import CategorySeed, Coordinator, RunSpec
from bqscraper.db.origin_limiter import (
    OriginPermit,
    OriginRefusedError,
    record_origin_refusal,
    release_origin_permit,
    reserve_origin,
)
from bqscraper.fetch import FetchClient, PageFetcher
from bqscraper.health.rules import GateResult, run_gate
from bqscraper.refusals import is_refusal
from bqscraper.robots import ROBOTS_AGENT, robots_can_fetch
from bqscraper.worker import CrawlWorker

_ORIGIN = "https://www.diy.com"
_ROBOTS_URL = f"{_ORIGIN}/robots.txt"
_MIN_REQUEST_DELAY = 1.0
_PERMIT_WAIT_SECONDS = 120.0


@dataclass(frozen=True)
class LiveRunResult:
    run_id: UUID
    gate: GateResult
    products: int
    categories: int


class LiveCrawlError(RuntimeError):
    """A live run cannot safely proceed with the supplied policy or scope."""


def run_live_crawl(
    connection: Connection[Any],
    *,
    category_urls: Sequence[str],
    archive_root: Path,
    request_delay_seconds: float = _MIN_REQUEST_DELAY,
    fetcher: PageFetcher | None = None,
) -> LiveRunResult:
    """Discover category products, persist observations, and evaluate the rule gate."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise LiveCrawlError("live run requires an idle database connection")
    categories = _category_seeds(category_urls)
    if not math.isfinite(request_delay_seconds) or request_delay_seconds < _MIN_REQUEST_DELAY:
        raise ValueError(f"request delay must be at least {_MIN_REQUEST_DELAY} seconds")

    with connection.transaction():
        retailer = connection.execute(
            "SELECT id, name, base_url FROM retailer WHERE code = 'bq'"
        ).fetchone()
        if retailer is None:
            connection.execute(
                """
                INSERT INTO retailer (code, name, base_url)
                VALUES ('bq', 'B&Q UK', %s)
                ON CONFLICT (code) DO NOTHING
                """,
                (_ORIGIN,),
            )
            retailer = connection.execute(
                "SELECT id, name, base_url FROM retailer WHERE code = 'bq'"
            ).fetchone()
    if retailer is None or retailer[1:] != ("B&Q UK", _ORIGIN):
        raise LiveCrawlError("retailer code 'bq' has unexpected configuration")

    delay = timedelta(seconds=request_delay_seconds)

    def reserve(origin: str) -> OriginPermit | None:
        deadline = time.monotonic() + _PERMIT_WAIT_SECONDS
        while True:
            permit = reserve_origin(connection, origin, request_delay=delay)
            if permit is not None:
                return permit
            if time.monotonic() >= deadline:
                raise LiveCrawlError(f"timed out waiting for an origin permit: {origin}")
            time.sleep(0.25)

    live_fetcher = (
        fetcher
        if fetcher is not None
        else FetchClient(
            reserve,
            lambda permit: release_origin_permit(connection, permit),
            user_agent=f"bqscraper/{__version__} (take-home exercise)",
        )
    )
    robots_response = live_fetcher.fetch(_ROBOTS_URL)
    if robots_response.status != 200:
        if is_refusal(robots_response.status, robots_response.body):
            record_origin_refusal(connection, _ORIGIN, f"robots.txt HTTP {robots_response.status}")
            raise OriginRefusedError(f"origin refused robots.txt: HTTP {robots_response.status}")
        raise LiveCrawlError(f"robots.txt must return HTTP 200, got {robots_response.status}")

    robots_txt = robots_response.body.decode("utf-8", errors="replace")
    if not all(
        robots_can_fetch(robots_txt, category.url, status_code=200) for category in categories
    ):
        raise LiveCrawlError("robots.txt disallows one or more requested category URLs")

    policy = Protego.parse(robots_txt)
    crawl_delay = policy.crawl_delay(ROBOTS_AGENT)
    if crawl_delay is None:
        crawl_delay = policy.crawl_delay("*")
    if crawl_delay is not None:
        delay = max(delay, timedelta(seconds=float(crawl_delay)))

    robots_hash = hashlib.sha256(robots_response.body).hexdigest()
    spec = RunSpec(
        retailer_id=retailer[0],
        run_date=datetime.now(UTC).date(),
        kind="manual",
        categories=tuple(categories),
        scope={
            "country": "UK",
            "source": "live-scrapling" if fetcher is None else "injected-fetcher",
            "request_delay_seconds": delay.total_seconds(),
        },
        context_key="live-category-crawl",
        parser_version=__version__,
        robots_hash=robots_hash,
    )

    with Coordinator(connection, retailer[0]) as coordinator:
        run = coordinator.create_or_resume(spec)
        worker = CrawlWorker(
            connection,
            run_id=run.run_id,
            fetcher=live_fetcher,
            archive_root=archive_root,
            robots_allowed=lambda url: robots_can_fetch(
                robots_txt, url, status_code=200, user_agent=ROBOTS_AGENT
            ),
        )
        while worker.process_one() is not None:
            pass
        coordinator.collect(run.run_id)

    gate = run_gate(connection, run.run_id)
    row = connection.execute(
        "SELECT count(*) FROM run_product WHERE run_id = %s",
        (run.run_id,),
    ).fetchone()
    if row is None:
        raise LiveCrawlError("could not count products in the completed run")
    return LiveRunResult(
        run_id=run.run_id,
        gate=gate,
        products=int(row[0]),
        categories=len(categories),
    )


def _category_seeds(category_urls: Sequence[str]) -> tuple[CategorySeed, ...]:
    if not category_urls:
        raise ValueError("at least one --category URL is required")
    categories: list[CategorySeed] = []
    seen: set[str] = set()
    for url in category_urls:
        parts = urlsplit(url)
        if (
            parts.scheme.lower() != "https"
            or parts.netloc.lower() not in {"www.diy.com", "www.diy.com:443"}
            or not parts.path.endswith(".cat")
            or parts.query
            or parts.fragment
        ):
            raise ValueError("category URLs must be bare https://www.diy.com/*.cat URLs")
        canonical_url = f"{_ORIGIN}{parts.path}"
        if canonical_url in seen:
            raise ValueError(f"duplicate category URL: {canonical_url}")
        seen.add(canonical_url)
        slug = unquote(parts.path.rsplit("/", 1)[-1][:-4])
        name = slug.replace("-", " ").strip().title()
        if not name:
            raise ValueError(f"could not infer category name from URL: {url}")
        categories.append(CategorySeed(canonical_url, name))
    return tuple(categories)
