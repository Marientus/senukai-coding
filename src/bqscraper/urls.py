"""URL scope and deduplication keys for diy.com product and category pages."""

import re
from dataclasses import dataclass
from urllib.parse import unquote, unquote_plus, urlsplit

_HOST = "www.diy.com"
_PRODUCT_PATH = re.compile(r"/departments/[^/]+/([0-9]+)_BQ\.prd")
_TRACKING_KEYS = {"gclid", "fbclid", "msclkid"}


@dataclass(frozen=True)
class CrawlURL:
    url: str
    key: str
    product_id: str | None


def canonicalize_url(url: str) -> CrawlURL:
    """Return a crawl URL and key, or raise ValueError for an out-of-scope URL."""
    if any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise ValueError("crawl URL contains whitespace or control characters")
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() not in {_HOST, f"{_HOST}:443"}:
        raise ValueError("crawl URL must use the diy.com HTTPS origin")

    subpaths = [unquote(segment) for segment in parts.path.split("/")[1:]]
    if not subpaths or any(
        not segment
        or segment in {".", ".."}
        or any(char in "/\\%?#" or ord(char) < 32 or ord(char) == 127 for char in segment)
        for segment in subpaths
    ):
        raise ValueError("invalid crawl URL path")
    match = _PRODUCT_PATH.fullmatch(parts.path)
    if match is None and not (subpaths[-1].endswith(".cat") and parts.path.endswith(".cat")):
        raise ValueError("crawl URL is not a product or category page")

    query = "&".join(pair for pair in parts.query.split("&") if not _is_tracking(pair))
    canonical = parts._replace(netloc=_HOST, query=query, fragment="").geturl()
    product_id = match.group(1) if match else None
    return CrawlURL(canonical, product_id or canonical, product_id)


def product_id_from_url(url: str | None) -> str | None:
    """Read the product ID from an in-scope URL, if one is present."""
    if not url:
        return None
    try:
        return canonicalize_url(url).product_id
    except ValueError:
        return None


def _is_tracking(pair: str) -> bool:
    key = unquote_plus(pair.partition("=")[0]).lower()
    return key.startswith("utm_") or key in _TRACKING_KEYS
