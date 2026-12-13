"""Collect a small, polite sample of live diy.com product pages for schema profiling.

Two steps, run by a person, not by the production crawler:

    # 1. pick product URLs from the Common Crawl index (never contacts diy.com)
    uv run python scripts/live_profile.py sample --out data/raw/live-profile/urls.json

    # 2. open each URL in a visible Chrome window and archive the raw responses (WARC)
    uv run python scripts/live_profile.py crawl --urls data/raw/live-profile/urls.json \\
        --out data/raw/live-profile

Rules the crawl enforces: robots.txt is fetched first and obeyed (fail closed if it cannot be
read); one page at a time with a delay of at least 1 s; only the HTML document is requested
(no scripts, styles, API calls or images), so each page is one request to the site; the
browser's own user agent is used unchanged (no stealth, no fingerprint changes). On a refusal
(403/429/503 or a challenge page) it backs off: honours Retry-After, otherwise cools down
5, 10, 20 min with jitter, doubles the delay between pages, and retries the same URL with the
same identity. After 3 refusals in a row it stops. Re-running with the same --out resumes;
refused and failed URLs are retried.
"""

import argparse
import email.utils
import hashlib
import json
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from typing import IO, Any

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from bqscraper.refusals import is_refusal
from bqscraper.robots import ROBOTS_AGENT, robots_can_fetch

ORIGIN = "https://www.diy.com"
# diy.com robots.txt names Crawl-delay: 1 (for Pinterestbot); we never go faster than that.
MIN_DELAY_S = 1.0
STOP_AFTER_TRANSIENT = 3
# After a refusal (403/429/503): cool down 5, 10, 20 min (+ jitter), then give up for the run.
MAX_COOLDOWNS = 3
COOLDOWN_BASE_S = 300.0
MAX_DELAY_S = 60.0
# Only the HTML document is requested: one request per page to the origin.
ALLOWED_RESOURCES = frozenset({"document"})
_PDP_PATH = re.compile(r"^/departments/[^/]+/[0-9A-Za-z]+_BQ\.prd$")
_PRODUCT_JSONLD = re.compile(rb'"@type"\s*:\s*"Product"')

CC_CRAWL = "CC-MAIN-2026-47"
CC_INDEX = "https://index.commoncrawl.org"
CC_USER_AGENT = "bqscraper-fixture-builder (take-home exercise)"


# ---------------------------------------------------------------- pure helpers (unit-tested)


def normalise_pdp_url(url: str) -> str | None:
    """Canonical https product-page URL without query/fragment, or None if not a PDP."""
    parts = urllib.parse.urlsplit(url.strip())
    if parts.hostname != "www.diy.com" or not _PDP_PATH.match(parts.path):
        return None
    return f"https://www.diy.com{parts.path}"


def sample_urls(urls: Iterable[str], n: int, seed: int) -> list[str]:
    """Deterministic random sample of unique URLs (independent of input order)."""
    population = sorted(set(urls))
    if len(population) <= n:
        return population
    return random.Random(seed).sample(population, n)


def classify(status: int, body: bytes) -> str:
    """Outcome of one fetch: ok, refused, not_found, transient or no_product_data."""
    if is_refusal(status, body):
        return "refused"
    if status in (404, 410):
        return "not_found"
    if status != 200:
        return "transient"
    if _PRODUCT_JSONLD.search(body):
        return "ok"
    return "no_product_data"


def is_allowed_resource(resource_type: str) -> bool:
    return resource_type in ALLOWED_RESOURCES


def should_stop(
    outcome: str,
    consecutive_transient: int,
    consecutive_refused: int = 0,
    max_cooldowns: int = MAX_COOLDOWNS,
) -> bool:
    """Circuit breaker: stop after too many errors, or once refusal cooldowns are used up."""
    if outcome == "refused":
        return consecutive_refused > max_cooldowns
    return consecutive_transient >= STOP_AFTER_TRANSIENT


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from an HTTP Retry-After header (delay-seconds or HTTP-date, RFC 9110)."""
    if value is None:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    seconds = (when - now).total_seconds()
    return seconds if seconds >= 0 else None


def cooldown_seconds(attempt: int, retry_after: float | None, rng: random.Random) -> float:
    """Exponential backoff with jitter after a refusal; a longer Retry-After always wins."""
    backoff = COOLDOWN_BASE_S * 2.0 ** (attempt - 1)
    ours = backoff + rng.uniform(0, backoff / 2)
    return max(ours, retry_after) if retry_after is not None else ours


def slowed_delay(current: float) -> float:
    return min(current * 2, MAX_DELAY_S)


def robots_allows(robots_txt: str, url: str) -> bool:
    return robots_can_fetch(robots_txt, url, status_code=200, user_agent=ROBOTS_AGENT)


def next_delay(base: float, jitter: float, rng: random.Random) -> float:
    if base < MIN_DELAY_S:
        raise ValueError(f"delay must be at least {MIN_DELAY_S}s")
    return base + rng.uniform(0, jitter)


def clean_headers(headers: Mapping[str, str], body_length: int) -> list[tuple[str, str]]:
    """Headers describing the decoded body we store (the browser already removed encodings)."""
    dropped = {"content-encoding", "transfer-encoding", "content-length"}
    kept = [(k, v) for k, v in headers.items() if k.lower() not in dropped]
    return [*kept, ("content-length", str(body_length))]


def write_response_record(
    handle: IO[bytes], url: str, status: int, headers: Mapping[str, str], body: bytes
) -> None:
    writer = WARCWriter(handle, gzip=True)
    http_headers = StatusAndHeaders(
        str(status), clean_headers(headers, len(body)), protocol="HTTP/1.1"
    )
    record = writer.create_warc_record(
        url, "response", payload=BytesIO(body), http_headers=http_headers
    )
    writer.write_record(record)


def write_warcinfo(handle: IO[bytes], info: dict[str, str]) -> None:
    writer = WARCWriter(handle, gzip=True)
    writer.write_record(writer.create_warcinfo_record("pages.warc.gz", info))


def final_outcomes(results_path: Path) -> dict[str, str]:
    """Latest outcome per URL (a URL may have several rows after retries)."""
    if not results_path.exists():
        return {}
    latest: dict[str, str] = {}
    for line in results_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            latest[row["url"]] = row["outcome"]
    return latest


def load_done(results_path: Path) -> set[str]:
    """URLs with a final outcome; refused and transient fetches are retried on the next run."""
    return {
        url
        for url, outcome in final_outcomes(results_path).items()
        if outcome not in ("transient", "refused")
    }


def read_url_list(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        urls: list[str] = json.loads(text)["urls"]
        return urls
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


# ---------------------------------------------------------------- step 1: sample from CC index


def _cc_get(url: str) -> bytes:
    for attempt in range(5):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": CC_USER_AGENT})
            with urllib.request.urlopen(request, timeout=180) as response:
                data: bytes = response.read()
                return data
        except OSError as exc:
            print(f"  Common Crawl index error ({exc}); retrying", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Common Crawl index unavailable: {url}")


def cmd_sample(args: argparse.Namespace) -> int:
    # Filtering happens here, not server-side: server-side filters make the index time out.
    base = [("url", "www.diy.com/departments/*"), ("output", "json")]
    endpoint = f"{CC_INDEX}/{args.crawl}-index"
    count_url = f"{endpoint}?{urllib.parse.urlencode([*base, ('showNumPages', 'true')])}"
    num_pages = int(json.loads(_cc_get(count_url))["pages"])
    found: set[str] = set()
    failed_pages = 0
    for page in range(num_pages):
        print(f"reading Common Crawl index page {page + 1}/{num_pages} ...")
        try:
            raw = _cc_get(f"{endpoint}?{urllib.parse.urlencode([*base, ('page', str(page))])}")
        except RuntimeError as exc:
            failed_pages += 1
            print(f"  skipped: {exc}", file=sys.stderr)
            continue
        for line in raw.decode("utf-8").splitlines():
            row = json.loads(line)
            if row.get("status") != "200" or "html" not in row.get("mime", ""):
                continue
            url = normalise_pdp_url(row["url"].replace("http://", "https://", 1))
            if url:
                found.add(url)
        time.sleep(1.0)
    if not found:
        print("no product URLs found; try again later", file=sys.stderr)
        return 1
    chosen = sample_urls(found, args.n, args.seed)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "source": f"Common Crawl index {args.crawl}, www.diy.com/departments/*, status 200, html",
        "index_pages_failed": failed_pages,
        "population": len(found),
        "seed": args.seed,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "urls": chosen,
    }
    out.write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    print(f"{len(found)} product URLs in the index; wrote {len(chosen)} to {out}")
    return 0


# ---------------------------------------------------------------- step 2: browser crawl


def _append_result(results_path: Path, row: dict[str, Any]) -> None:
    with results_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def cmd_crawl(args: argparse.Namespace) -> int:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    warc_path = out / "pages.warc.gz"
    done = load_done(results_path)
    todo = [u for u in read_url_list(Path(args.urls)) if u not in done][: args.max]
    print(f"{len(done)} already done, {len(todo)} to fetch -> {out}")
    if not todo:
        return 0
    rng = random.Random()
    next_delay(args.delay, args.jitter, rng)  # validate before opening a browser

    with sync_playwright() as p, warc_path.open("ab") as warc:
        if warc.tell() == 0:
            write_warcinfo(
                warc,
                {
                    "software": "bqscraper scripts/live_profile.py",
                    "operator": args.operator,
                    "method": f"{args.channel} via Playwright, headless={args.headless}, "
                    "browser user agent unchanged, only the HTML document requested",
                    "note": "Bodies are as decoded by the browser; content-encoding removed.",
                },
            )
        browser = p.chromium.launch(channel=args.channel, headless=args.headless)
        page = browser.new_context().new_page()
        page.route(
            "**/*",
            lambda route: (
                route.abort()
                if not is_allowed_resource(route.request.resource_type)
                else route.continue_()
            ),
        )

        robots_url = f"{ORIGIN}/robots.txt"
        response = page.goto(robots_url, wait_until="domcontentloaded", timeout=45_000)
        if response is None or response.status != 200:
            status = None if response is None else response.status
            print(f"STOP: robots.txt returned {status}; failing closed (nothing fetched).")
            browser.close()
            return 2
        robots_body = response.body()
        write_response_record(warc, robots_url, 200, response.headers, robots_body)
        robots_txt = robots_body.decode("utf-8", errors="replace")

        transient = 0
        refused = 0
        delay = args.delay
        for index, url in enumerate(todo, start=1):
            if not robots_allows(robots_txt, url):
                row: dict[str, Any] = {"url": url, "fetched_at": datetime.now(UTC).isoformat()}
                row["outcome"] = "skipped_robots"
                _append_result(results_path, row)
                print(f"[{index}/{len(todo)}] skipped (robots.txt) {url}")
                continue
            while True:  # the same URL is retried only after a refusal cooldown
                time.sleep(next_delay(delay, args.jitter, rng))
                row = {"url": url, "fetched_at": datetime.now(UTC).isoformat()}
                retry_after: float | None = None
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                    if response is None:
                        raise PlaywrightError("no navigation response")
                    status, body = response.status, response.body()
                    write_response_record(warc, url, status, response.headers, body)
                    retry_after = parse_retry_after(
                        response.headers.get("retry-after"), datetime.now(UTC)
                    )
                    row |= {
                        "status": status,
                        "final_url": response.url,
                        "bytes": len(body),
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "outcome": classify(status, body),
                    }
                    if retry_after is not None:
                        row["retry_after_s"] = retry_after
                except PlaywrightError as exc:
                    row |= {"outcome": "transient", "error": str(exc).splitlines()[0]}
                transient = transient + 1 if row["outcome"] == "transient" else 0
                refused = refused + 1 if row["outcome"] == "refused" else 0
                stop = should_stop(row["outcome"], transient, refused, args.max_cooldowns)
                if row["outcome"] == "refused" and not stop:
                    wait = cooldown_seconds(refused, retry_after, rng)
                    delay = slowed_delay(delay)
                    row["cooldown_s"] = round(wait)
                _append_result(results_path, row)
                print(f"[{index}/{len(todo)}] {row.get('status', '-')} {row['outcome']:<15} {url}")
                if stop or row["outcome"] != "refused":
                    break
                print(
                    f"  refused ({refused}/{args.max_cooldowns}): cooling down "
                    f"{row['cooldown_s'] // 60} min {row['cooldown_s'] % 60} s, then retrying "
                    f"the same URL; delay between pages is now {delay:.0f} s"
                )
                time.sleep(row["cooldown_s"])
            if stop:
                reason = "refused" if row["outcome"] == "refused" else "too many errors"
                print(f"STOP: {reason}. Re-run later with the same --out to resume.")
                break
        browser.close()

    outcomes = final_outcomes(results_path)
    totals = Counter(outcomes.values())
    print("totals:", dict(totals))
    unfinished = [
        url for url in todo if outcomes.get(url) in {"refused", "transient", "skipped_robots"}
    ]
    if unfinished:
        print(f"capture incomplete: {len(unfinished)} requested URL(s) still need attention")
        return 1
    return 0


def normalise_category_url(url: str) -> str:
    """Bare https diy.com category URL, or ValueError."""
    parts = urllib.parse.urlsplit(url.strip())
    if (
        parts.scheme != "https"
        or parts.hostname != "www.diy.com"
        or not parts.path.endswith(".cat")
        or parts.query
        or parts.fragment
    ):
        raise ValueError(f"category must be a bare https://www.diy.com/*.cat URL: {url}")
    return f"{ORIGIN}{parts.path}"


def cmd_discover(args: argparse.Namespace) -> int:
    """Walk category pages (and their pagination) and write the product URLs they link to."""
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    from bqscraper.parse.listing import parse_listing

    categories = [normalise_category_url(url) for url in args.category]
    if len(categories) != len(set(categories)):
        raise ValueError("duplicate --category URL")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    warc_path = out / "pages.warc.gz"
    rng = random.Random()
    next_delay(args.delay, args.jitter, rng)

    summary: list[dict[str, Any]] = []
    product_urls: list[str] = []
    seen_products: set[str] = set()
    stopped: str | None = None
    with sync_playwright() as p, warc_path.open("ab") as warc:
        if warc.tell() == 0:
            write_warcinfo(
                warc,
                {
                    "software": "bqscraper scripts/live_profile.py discover",
                    "operator": args.operator,
                    "method": f"{args.channel} via Playwright, headless={args.headless}, "
                    "browser user agent unchanged, only the HTML document requested",
                    "note": "Bodies are as decoded by the browser; content-encoding removed.",
                },
            )
        browser = p.chromium.launch(channel=args.channel, headless=args.headless)
        page = browser.new_context().new_page()
        page.route(
            "**/*",
            lambda route: (
                route.abort()
                if not is_allowed_resource(route.request.resource_type)
                else route.continue_()
            ),
        )
        robots_url = f"{ORIGIN}/robots.txt"
        response = page.goto(robots_url, wait_until="domcontentloaded", timeout=45_000)
        if response is None or response.status != 200:
            status = None if response is None else response.status
            print(f"STOP: robots.txt returned {status}; failing closed (nothing fetched).")
            browser.close()
            return 2
        robots_body = response.body()
        write_response_record(warc, robots_url, 200, response.headers, robots_body)
        robots_txt = robots_body.decode("utf-8", errors="replace")

        for category in categories:
            if args.target_products is not None and len(product_urls) >= args.target_products:
                # Categories are only ever imported whole, so stop before starting another.
                skipped = categories[categories.index(category) :]
                print(f"target of {args.target_products} reached; not starting {len(skipped)} more")
                break
            entry: dict[str, Any] = {"category": category, "pages": [], "product_urls": []}
            summary.append(entry)
            url: str | None = category
            while url is not None and len(entry["pages"]) < args.max_pages:
                if not robots_allows(robots_txt, url):
                    entry["stopped"] = f"robots.txt disallows {url}"
                    break
                time.sleep(next_delay(args.delay, args.jitter, rng))
                row: dict[str, Any] = {
                    "url": url,
                    "kind": "category",
                    "fetched_at": datetime.now(UTC).isoformat(),
                }
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                    if response is None:
                        raise PlaywrightError("no navigation response")
                    status, body = response.status, response.body()
                    write_response_record(warc, url, status, response.headers, body)
                except PlaywrightError as exc:
                    row |= {"outcome": "transient", "error": str(exc).splitlines()[0]}
                    _append_result(results_path, row)
                    stopped = f"browser error on {url}"
                    break
                outcome = "refused" if is_refusal(status, body) else "ok"
                if outcome == "ok" and status != 200:
                    outcome = "not_found" if status in (404, 410) else "transient"
                row |= {
                    "status": status,
                    "final_url": response.url,
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "outcome": outcome,
                }
                if outcome != "ok":
                    _append_result(results_path, row)
                    print(f"{status} {outcome:<10} {url}")
                    stopped = f"{outcome} (HTTP {status}) on {url}"
                    break
                listing = parse_listing(body, url)
                if not entry["pages"] and listing.advertised_total is None:
                    # A landing page (sub-category tiles, a few promoted products) has no
                    # paging data, so it cannot prove completeness and is left out.
                    _append_result(results_path, row | {"note": "not a product listing"})
                    print(f"{status} skipped: not a product listing page {url}")
                    summary.remove(entry)
                    break
                new = [u for u in listing.product_urls if u not in seen_products]
                seen_products.update(new)
                product_urls.extend(new)
                entry["product_urls"].extend(listing.product_urls)
                entry["pages"].append(url)
                entry["advertised_total"] = listing.advertised_total
                entry["terminal_evidence"] = listing.terminal_evidence
                row |= {
                    "products_on_page": len(listing.product_urls),
                    "displayed_count": listing.displayed_count,
                    "advertised_total": listing.advertised_total,
                    "next_page_url": listing.next_page_url,
                }
                _append_result(results_path, row)
                print(
                    f"{status} page {len(entry['pages'])}: {len(listing.product_urls)} products "
                    f"(shown {listing.displayed_count} of {listing.advertised_total}) {url}"
                )
                url = listing.next_page_url
            if not stopped and entry in summary and entry.get("terminal_evidence") is None:
                stopped = entry.get("stopped") or (
                    f"{category} was not fully discovered within --max-pages {args.max_pages}"
                )
            if stopped:
                break
        browser.close()

    (out / "categories.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    meta = {
        "source": "live category discovery via scripts/live_profile.py discover",
        "categories": [entry["category"] for entry in summary],
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "urls": product_urls,
    }
    (out / "urls.json").write_text(json.dumps(meta, indent=1) + "\n", encoding="utf-8")
    print(f"discovered {len(product_urls)} unique product URLs -> {out / 'urls.json'}")
    if stopped:
        print(f"STOP: {stopped}. Nothing is retried automatically.")
        return 1
    return 0


def _add_browser_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--delay", type=float, default=1.0, help=f"seconds between pages (>= {MIN_DELAY_S})"
    )
    parser.add_argument("--jitter", type=float, default=1.0)
    parser.add_argument("--channel", default="chrome", help="installed browser: chrome or msedge")
    parser.add_argument(
        "--headless",
        action="store_true",
        help="hide the browser window (note: diy.com refuses headless Chrome with 503)",
    )
    parser.add_argument("--operator", default="", help="who ran this (recorded in the WARC)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    s = sub.add_parser("sample", help="pick product URLs from the Common Crawl index")
    s.add_argument("--out", required=True)
    s.add_argument("--n", type=int, default=100)
    s.add_argument("--seed", type=int, default=20261212)
    s.add_argument("--crawl", default=CC_CRAWL)
    s.set_defaults(func=cmd_sample)

    c = sub.add_parser("crawl", help="fetch the URLs in a real browser and archive them")
    c.add_argument("--urls", required=True, help=".json from 'sample' or a .txt list")
    c.add_argument("--out", required=True)
    c.add_argument("--max", type=int, default=100, help="at most this many pages per run")
    c.add_argument(
        "--delay", type=float, default=1.0, help=f"seconds between pages (>= {MIN_DELAY_S})"
    )
    c.add_argument("--jitter", type=float, default=1.0)
    c.add_argument(
        "--max-cooldowns",
        type=int,
        default=MAX_COOLDOWNS,
        help="refusal cooldowns before stopping (0 = stop at the first refusal)",
    )
    c.add_argument("--channel", default="chrome", help="installed browser: chrome or msedge")
    c.add_argument(
        "--headless",
        action="store_true",
        help="hide the browser window (note: diy.com refuses headless Chrome with 503)",
    )
    c.add_argument("--operator", default="", help="who ran this (recorded in the WARC)")
    c.set_defaults(func=cmd_crawl)

    d = sub.add_parser("discover", help="walk category pages and list the products they link")
    d.add_argument("--category", action="append", required=True, help="repeat for several")
    d.add_argument("--out", required=True)
    d.add_argument("--max-pages", type=int, default=1, help="pages per category (pagination)")
    d.add_argument(
        "--target-products",
        type=int,
        default=None,
        help="do not start another category once this many unique products are found",
    )
    _add_browser_args(d)
    d.set_defaults(func=cmd_discover)

    args = parser.parse_args(argv)
    result: int = args.func(args)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
