"""Extract product links and conservative coverage evidence from a category page."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, TypeGuard
from urllib.parse import parse_qsl, urljoin, urlsplit

from scrapling.parser import Selector

from bqscraper.parse.turbostream import TurboStreamError, extract_router_state, plp_paging
from bqscraper.urls import canonicalize_url

_COUNT = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_ADVERTISED_TOTAL = re.compile(
    rf"\bShowing\s+({_COUNT})\s+of\s+({_COUNT})\s+products?\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ListingPage:
    product_ids: tuple[str, ...]
    product_urls: tuple[str, ...]
    next_page_url: str | None
    displayed_count: int | None
    advertised_total: int | None
    terminal_evidence: Literal["advertised_total_reached"] | None


def parse_listing(page_html: bytes | str, category_url: str) -> ListingPage:
    """Parse product IDs, pagination, and explicit completeness evidence."""
    html_text = (
        page_html.decode("utf-8-sig", errors="replace")
        if isinstance(page_html, bytes)
        else page_html
    )
    category = canonicalize_url(category_url)
    if category.product_id is not None:
        raise ValueError("listing URL must identify a category page")

    selector = Selector(html_text)
    product_ids: list[str] = []
    product_urls: list[str] = []
    seen: set[str] = set()
    for anchor in selector.css("a[href]"):
        href = anchor.attrib.get("href")
        if not href:
            continue
        try:
            product = canonicalize_url(urljoin(category.url, href))
        except ValueError:
            continue
        if product.product_id is None or product.product_id in seen:
            continue
        seen.add(product.product_id)
        product_ids.append(product.product_id)
        product_urls.append(product.url)

    text = " ".join(selector.get_all_text().split())
    total_match = _ADVERTISED_TOTAL.search(text)
    displayed_count = int(total_match.group(1).replace(",", "")) if total_match else None
    advertised_total = int(total_match.group(2).replace(",", "")) if total_match else None
    next_page_url = _next_page_url(selector, category.url)
    terminal_evidence: Literal["advertised_total_reached"] | None = None
    paging = _paging(html_text)
    if paging is not None:
        # The visible "Showing X of Y" counts only this page (plus sponsored tiles); the
        # embedded paging gives the cumulative record range and the organic total.
        first_record, last_record, advertised_total = paging
        displayed_count = last_record
        if (
            next_page_url is None
            and last_record >= advertised_total
            and len(product_ids) >= last_record - first_record + 1
        ):
            terminal_evidence = "advertised_total_reached"
    elif (
        next_page_url is None
        and displayed_count is not None
        and advertised_total is not None
        and displayed_count >= advertised_total
        and len(product_ids) >= advertised_total
    ):
        terminal_evidence = "advertised_total_reached"
    return ListingPage(
        product_ids=tuple(product_ids),
        product_urls=tuple(product_urls),
        next_page_url=next_page_url,
        displayed_count=displayed_count,
        advertised_total=advertised_total,
        terminal_evidence=terminal_evidence,
    )


def _paging(html_text: str) -> tuple[int, int, int] | None:
    """(firstRecord, lastRecord, totalResults) from the embedded router state, if valid."""
    try:
        paging = plp_paging(extract_router_state(html_text))
    except TurboStreamError:
        return None
    if paging is None:
        return None
    first, last, total = (paging.get(key) for key in ("firstRecord", "lastRecord", "totalResults"))
    if not (_is_int(first) and _is_int(last) and _is_int(total)):
        return None
    if total < 0 or first < 0 or last < first - 1:
        return None
    return first, last, total


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _next_page_url(selector: Selector, category_url: str) -> str | None:
    category_parts = urlsplit(category_url)
    current_page = _page_number(category_parts.query) or 1
    candidates: list[tuple[int, str]] = []
    for anchor in selector.css("a[href]"):
        href = anchor.attrib.get("href")
        if not href:
            continue
        try:
            candidate = canonicalize_url(urljoin(category_url, href))
        except ValueError:
            continue
        parts = urlsplit(candidate.url)
        page_number = _page_number(parts.query)
        if (
            candidate.product_id is None
            and parts.path == category_parts.path
            and page_number is not None
            and page_number > current_page
        ):
            candidates.append((page_number, candidate.url))
    return min(candidates)[1] if candidates else None


def _page_number(query: str) -> int | None:
    values = [
        value for key, value in parse_qsl(query, keep_blank_values=True) if key.casefold() == "page"
    ]
    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
        return None
    page_number = int(values[0])
    return page_number if page_number > 0 else None
