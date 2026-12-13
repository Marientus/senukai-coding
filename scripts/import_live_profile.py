"""Import a saved live-profile WARC through the normal crawl and health pipeline.

If the profile was produced by `live_profile.py discover` (it has categories.json), the
archived real category pages are replayed as the run's listings, so category membership,
pagination and coverage come from the site. Every category must have been walked to its last
page; a partial category is refused before a run is created.

Otherwise the URL list is wrapped in a generated manifest page. That manifest is not a live
category listing and does not prove catalogue coverage.

    uv run python scripts/import_live_profile.py --profile data/raw/live-2500
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
from warcio.archiveiterator import ArchiveIterator

from bqscraper.coordinator import CategorySeed, Coordinator, RunKind, RunSpec
from bqscraper.db.migrations import apply_migrations
from bqscraper.fetch import FetchResult, FixtureFetcher
from bqscraper.health.rules import GateResult, run_gate
from bqscraper.parse.listing import parse_listing
from bqscraper.robots import ROBOTS_AGENT, robots_can_fetch
from bqscraper.urls import canonicalize_url
from bqscraper.worker import CrawlWorker

_ORIGIN = "https://www.diy.com"
_ROBOTS_URL = f"{_ORIGIN}/robots.txt"
_RETAILER_CODE = "bq"
_RETAILER_NAME = "B&Q UK"
_DEFINITIVE_FAILURES = {("not_found", 404), ("not_found", 410), ("no_product_data", 200)}
CYCLE_CONTEXT_KEY = "live-category-cycle"
PARSER_VERSION = "bqscraper-live-profile-import-v2"


@dataclass(frozen=True)
class CategoryCapture:
    url: str
    name: str
    pages: tuple[str, ...]


@dataclass(frozen=True)
class ProfileBundle:
    urls: tuple[str, ...]
    excluded_urls: tuple[str, ...]
    responses: dict[str, FetchResult]
    captured_at: dict[str, datetime]
    robots_txt: str
    robots_hash: str
    archive_hash: str
    manifest_hash: str
    url_source: str
    categories: tuple[CategoryCapture, ...] = ()


class _CapturedFetcher(FixtureFetcher):
    def __init__(
        self,
        responses: dict[str, FetchResult],
        captured_at: dict[str, datetime],
    ) -> None:
        super().__init__(responses)
        self._captured_at = captured_at
        self.current_time = datetime.now(UTC)

    def fetch(self, url: str) -> FetchResult:
        result = super().fetch(url)
        self.current_time = self._captured_at.get(url, datetime.now(UTC))
        return result


def load_profile(
    profile: Path,
    *,
    successful_only: bool = False,
    include_definitive_failures: bool = False,
) -> ProfileBundle:
    """Load and validate successful product captures and robots policy from WARC.

    With include_definitive_failures, product pages whose final outcome was definitive
    (404/410, or HTTP 200 without product data) are replayed as captured, so the worker
    records them and the coverage rule judges them. Transient or refused fetches still block.
    """
    manifest_path = profile / "urls.json"
    results_path = profile / "results.jsonl"
    archive_path = profile / "pages.warc.gz"
    for path in (manifest_path, results_path, archive_path):
        if not path.is_file():
            raise ValueError(f"profile input is missing: {path.name}")

    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    urls_value = manifest.get("urls")
    if not isinstance(urls_value, list) or not urls_value:
        raise ValueError("URL manifest must contain a non-empty urls list")
    urls = tuple(urls_value)
    if any(not isinstance(url, str) for url in urls) or len(urls) != len(set(urls)):
        raise ValueError("URL manifest must contain unique string URLs")
    for url in urls:
        canonical = canonicalize_url(url)
        if canonical.product_id is None:
            raise ValueError(f"URL manifest contains a non-product URL: {url}")

    latest_results: dict[str, dict[str, Any]] = {}
    for line in results_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            result = json.loads(line)
            latest_results[result["url"]] = result
    definitive_failures = (
        {
            url
            for url in urls
            if (
                latest_results.get(url, {}).get("outcome"),
                latest_results.get(url, {}).get("status"),
            )
            in _DEFINITIVE_FAILURES
        }
        if include_definitive_failures
        else set()
    )
    successful_urls = tuple(
        url
        for url in urls
        if url in definitive_failures
        or (
            latest_results.get(url, {}).get("outcome") == "ok"
            and latest_results.get(url, {}).get("status") == 200
        )
    )
    excluded_urls = tuple(url for url in urls if url not in successful_urls)
    if excluded_urls and not successful_only:
        raise ValueError(f"URL does not have a successful live capture: {excluded_urls[0]}")
    if not successful_urls:
        raise ValueError("profile contains no successful live product captures")
    urls = successful_urls

    categories = _load_categories(profile / "categories.json")
    category_pages = {page for category in categories for page in category.pages}

    responses: dict[str, FetchResult] = {}
    captured_at: dict[str, datetime] = {}
    robots_body: bytes | None = None
    latest_product_status: dict[str, int] = {}
    with archive_path.open("rb") as archive:
        for record in ArchiveIterator(archive):
            if record.rec_type != "response" or record.http_headers is None:
                continue
            target = record.rec_headers.get_header("WARC-Target-URI")
            if not isinstance(target, str):
                continue
            status = int(record.http_headers.get_statuscode())
            body = record.content_stream().read()
            headers = dict(record.http_headers.headers)
            if target == _ROBOTS_URL:
                if status != 200:
                    raise ValueError(f"archived robots.txt response was HTTP {status}")
                robots_body = body
            if target in category_pages:
                if status != 200:
                    raise ValueError(f"archived category page was HTTP {status}: {target}")
                responses[target] = FetchResult(target, target, status, headers, body)
                captured_at[target] = _warc_time(record, target)
                continue
            if target not in urls:
                continue
            latest_product_status[target] = status
            if status != 200 and target not in definitive_failures:
                responses.pop(target, None)
                captured_at.pop(target, None)
                continue
            responses[target] = FetchResult(target, target, status, headers, body)
            captured_at[target] = _warc_time(record, target)

    if robots_body is None:
        raise ValueError("WARC does not contain a successful robots.txt response")
    missing_pages = category_pages - responses.keys()
    if missing_pages:
        raise ValueError(f"WARC is missing category page: {next(iter(missing_pages))}")
    for category in categories:
        last = parse_listing(responses[category.pages[-1]].body, category.pages[-1])
        if last.terminal_evidence is None:
            raise ValueError(
                f"category {category.url} was not fully discovered "
                f"({len(category.pages)} page(s) captured, next: {last.next_page_url}); "
                "re-run discover with a higher --max-pages"
            )
    listed = {
        url
        for page in category_pages
        for url in parse_listing(responses[page].body, page).product_urls
    }
    if listed - set(urls):
        raise ValueError(
            f"{len(listed - set(urls))} listed product(s) have no successful capture; "
            "capture them before importing category pages"
        )
    missing = set(urls) - responses.keys()
    if missing:
        first = next(iter(missing))
        status = latest_product_status.get(first)
        if status is not None:
            raise ValueError(f"latest archived product response was HTTP {status}: {first}")
        raise ValueError(f"WARC is missing {len(missing)} successful product response(s)")
    robots_txt = robots_body.decode("utf-8", errors="replace")
    if any(
        not robots_can_fetch(robots_txt, url, status_code=200, user_agent=ROBOTS_AGENT)
        for url in (*urls, *category_pages)
    ):
        raise ValueError("one or more captured URLs are disallowed by archived robots.txt")

    return ProfileBundle(
        urls=urls,
        excluded_urls=excluded_urls,
        responses=responses,
        captured_at=captured_at,
        robots_txt=robots_txt,
        robots_hash=hashlib.sha256(robots_body).hexdigest(),
        archive_hash=_sha256_file(archive_path),
        manifest_hash=hashlib.sha256(manifest_bytes).hexdigest(),
        url_source=str(manifest.get("source", "unspecified")),
        categories=categories,
    )


def _warc_time(record: Any, target: str) -> datetime:
    warc_date = record.rec_headers.get_header("WARC-Date")
    if not isinstance(warc_date, str):
        raise ValueError(f"archived response has no WARC-Date: {target}")
    return datetime.strptime(warc_date, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _load_categories(path: Path) -> tuple[CategoryCapture, ...]:
    """Captured category pages written by `live_profile.py discover`; empty if absent."""
    if not path.is_file():
        return ()
    captures: list[CategoryCapture] = []
    for entry in json.loads(path.read_text(encoding="utf-8")):
        url = entry["category"]
        if canonicalize_url(url).product_id is not None:
            raise ValueError(f"categories.json contains a non-category URL: {url}")
        pages = tuple(entry["pages"])
        if not pages:
            continue
        slug = url.rsplit("/", 1)[-1].removesuffix(".cat")
        captures.append(CategoryCapture(url, slug.replace("-", " ").title(), pages))
    return tuple(captures)


def build_manifest_listing(urls: tuple[str, ...]) -> tuple[str, bytes]:
    """Build a bounded listing fixture for exactly the supplied sample URLs."""
    digest = hashlib.sha256("\n".join(urls).encode("utf-8")).hexdigest()[:16]
    category_url = f"{_ORIGIN}/departments/profile-sample-{digest}.cat"
    anchors = "".join(
        f'<a href="{html.escape(url, quote=True)}">Captured product</a>' for url in urls
    )
    body = (f"{anchors}<p>Showing {len(urls)} of {len(urls)} products</p>").encode()
    return category_url, body


def create_profile_run(
    connection: psycopg.Connection[Any],
    *,
    profile: Path,
    archive_root: Path,
    successful_only: bool = False,
    cycle: bool = False,
) -> GateResult:
    """Persist the captured sample with CrawlWorker and evaluate normal rule checks.

    In cycle mode the run scope is only the captured categories, so repeated captures of the
    same category compare against its last published run (history, drift, not-observed).
    Capture provenance is kept in scrape_run.stats instead of the scope.
    """
    bundle = load_profile(
        profile, successful_only=successful_only, include_definitive_failures=cycle
    )
    if cycle and not bundle.categories:
        raise ValueError("cycle mode needs a category capture (categories.json)")
    captured_pages = {page for category in bundle.categories for page in category.pages}
    if bundle.categories:
        seeds = tuple(CategorySeed(c.url, c.name) for c in bundle.categories)
        responses = dict(bundle.responses)
    else:
        category_url, listing_body = build_manifest_listing(bundle.urls)
        seeds = (CategorySeed(category_url, "Live profile sample (synthetic manifest)"),)
        responses = {
            category_url: FetchResult(
                category_url,
                category_url,
                200,
                {"Content-Type": "text/html; charset=utf-8"},
                listing_body,
            ),
            **bundle.responses,
        }
    fetcher = _CapturedFetcher(responses, bundle.captured_at)

    with connection.transaction():
        connection.execute(
            """
            INSERT INTO retailer (code, name, base_url)
            VALUES (%s, %s, %s)
            ON CONFLICT (code) DO NOTHING
            """,
            (_RETAILER_CODE, _RETAILER_NAME, _ORIGIN),
        )
        retailer = connection.execute(
            "SELECT id, name, base_url FROM retailer WHERE code = %s",
            (_RETAILER_CODE,),
        ).fetchone()
        if retailer is None or retailer[1:] != (_RETAILER_NAME, _ORIGIN):
            raise RuntimeError(f"{_RETAILER_CODE} retailer has unexpected configuration")

    if cycle:
        run_kind: RunKind = "scheduled"
        scope: dict[str, object] = {
            "country": "UK",
            "source": "live-category-cycle",
            "listing_mode": "live_category_capture",
        }
    else:
        run_kind = "manual"
        scope = {
            "country": "UK",
            "source": "live-profile-warc-import",
            "url_source": bundle.url_source,
            "capture_archive": "pages.warc.gz",
            "capture_archive_sha256": bundle.archive_hash,
            "url_manifest_sha256": bundle.manifest_hash,
            "product_page_count": len(bundle.urls),
            "excluded_url_count": len(bundle.excluded_urls),
        }
        if bundle.categories:
            scope |= {
                "listing_mode": "live_category_capture",
                "captured_category_pages": sorted(captured_pages),
                "coverage_note": (
                    "Real category pages captured in a visible browser; every category was "
                    "walked to its last page before import."
                ),
            }
        else:
            scope |= {
                "listing_mode": "synthetic_sample_manifest",
                "coverage_note": (
                    "The generated listing enumerates only the captured URL sample; "
                    "it is not a live category listing or catalogue completeness evidence."
                ),
            }
    spec = RunSpec(
        retailer_id=retailer[0],
        run_date=datetime.now(UTC).date(),
        kind=run_kind,
        categories=seeds,
        scope=scope,
        context_key=(CYCLE_CONTEXT_KEY if cycle else f"live-profile-{bundle.manifest_hash[:16]}"),
        parser_version=PARSER_VERSION,
        robots_hash=bundle.robots_hash,
    )

    with Coordinator(connection, retailer[0]) as coordinator:
        run = coordinator.create_or_resume(spec)
        if cycle:
            _record_capture(connection, run.run_id, profile, bundle, captured_pages)
        worker = CrawlWorker(
            connection,
            run_id=run.run_id,
            fetcher=fetcher,
            archive_root=archive_root,
            robots_allowed=lambda url: robots_can_fetch(
                bundle.robots_txt, url, status_code=200, user_agent=ROBOTS_AGENT
            ),
            clock=lambda: fetcher.current_time,
        )
        while worker.process_one() is not None:
            pass
        listing_count = len(captured_pages) if bundle.categories else 1
        # Counted from the database so a resumed (previously interrupted) import is checked too.
        with connection.transaction():
            listing_states = connection.execute(
                "SELECT state FROM crawl_task WHERE run_id = %s AND stage = 'category'",
                (run.run_id,),
            ).fetchall()
        if len(listing_states) != listing_count or any(s != "done" for (s,) in listing_states):
            raise RuntimeError("profile import did not process every captured listing page")
        coordinator.collect(run.run_id)
    return run_gate(connection, run.run_id, quarantine_records=True)


def _record_capture(
    connection: psycopg.Connection[Any],
    run_id: UUID,
    profile: Path,
    bundle: ProfileBundle,
    captured_pages: set[str],
) -> None:
    """Store capture provenance on the run; refuse to resume a run from another capture."""
    capture = {
        "profile": str(profile),
        "url_source": bundle.url_source,
        "capture_archive_sha256": bundle.archive_hash,
        "url_manifest_sha256": bundle.manifest_hash,
        "product_page_count": len(bundle.urls),
        "excluded_url_count": len(bundle.excluded_urls),
        "captured_category_pages": sorted(captured_pages),
    }
    with connection.transaction():
        row = connection.execute(
            "SELECT stats -> 'capture' ->> 'capture_archive_sha256' FROM scrape_run WHERE id = %s",
            (run_id,),
        ).fetchone()
        if row is not None and row[0] not in (None, bundle.archive_hash):
            raise RuntimeError(
                f"running run {run_id} belongs to a different capture; finish or abort it first"
            )
        connection.execute(
            "UPDATE scrape_run SET stats = stats || jsonb_build_object('capture', %s::jsonb) "
            "WHERE id = %s",
            (json.dumps(capture), run_id),
        )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--archive-root", type=Path, default=Path("data/raw/profile-run"))
    parser.add_argument(
        "--successful-only",
        action="store_true",
        help="import only URLs whose latest profiler result is HTTP 200 with outcome ok",
    )
    args = parser.parse_args()
    if not args.database_url:
        parser.error("set DATABASE_URL or pass --database-url")

    with psycopg.connect(args.database_url) as connection:
        apply_migrations(connection)
        result = create_profile_run(
            connection,
            profile=args.profile,
            archive_root=args.archive_root,
            successful_only=args.successful_only,
        )
    print(
        json.dumps(
            {
                "run_id": str(result.run_id),
                "gate_status": result.status,
                "products": len(
                    load_profile(args.profile, successful_only=args.successful_only).urls
                ),
                "source": "live-profile-warc-import",
                "listing_mode": (
                    "live_category_capture"
                    if (args.profile / "categories.json").is_file()
                    else "synthetic_sample_manifest"
                ),
                "published": False,
                "checks": [
                    {
                        "name": check.name,
                        "status": check.status,
                        "blocking": check.blocking,
                        "metric": check.metric,
                        "threshold": check.threshold,
                        "details": dict(check.details),
                    }
                    for check in result.results
                    if check.status != "passed" or check.name == "record_quality"
                ],
            },
            default=str,
        )
    )
    return 0 if result.status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
