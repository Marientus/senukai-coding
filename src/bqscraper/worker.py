"""Fixture-capable workers for listing and product-page crawl tasks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from bqscraper.archive import ArchiveObject, archive_body
from bqscraper.db.frontier import (
    NewTask,
    TaskLease,
    TaskStage,
    claim_tasks,
    enqueue_tasks_in_transaction,
    fenced_completion,
    fenced_failure,
)
from bqscraper.db.origin_limiter import (
    OriginRefusedError,
    record_origin_cooldown,
    record_origin_refusal,
)
from bqscraper.fetch import PageFetcher
from bqscraper.hashing import canonical_content_hash
from bqscraper.models import Outcome, ProductRecord
from bqscraper.parse.listing import ListingPage, parse_listing
from bqscraper.parse.product import ProductParseError, parse_product
from bqscraper.refusals import is_refusal
from bqscraper.urls import canonicalize_url

ProductParser = Callable[[bytes, str, datetime], ProductRecord]
ListingParser = Callable[[bytes, str], ListingPage]


class WorkerError(RuntimeError):
    """A crawl task violates the worker's input or persistence contract."""


@dataclass(frozen=True)
class WorkerResult:
    task_id: UUID
    stage: TaskStage
    outcome: Outcome
    http_status: int | None
    raw_object_ref: str | None
    discovered_count: int = 0


class CrawlWorker:
    """Claim, fetch, archive, parse, and atomically record listing/PDP work."""

    def __init__(
        self,
        connection: Connection[Any],
        *,
        run_id: UUID,
        fetcher: PageFetcher,
        archive_root: Path,
        robots_allowed: Callable[[str], bool],
        product_parser: ProductParser = parse_product,
        listing_parser: ListingParser = parse_listing,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        retry_delay: timedelta = timedelta(seconds=30),
    ) -> None:
        if retry_delay < timedelta(0):
            raise ValueError("retry_delay cannot be negative")
        self._connection = connection
        self._run_id = run_id
        self._fetcher = fetcher
        self._archive_root = archive_root
        self._robots_allowed = robots_allowed
        self._product_parser = product_parser
        self._listing_parser = listing_parser
        self._clock = clock
        self._retry_delay = retry_delay

    def process_one(self) -> WorkerResult | None:
        leases = claim_tasks(
            self._connection,
            run_id=self._run_id,
            limit=1,
            stages=("category", "product"),
        )
        if not leases:
            return None
        lease = leases[0]
        task_url = self._validate_task(lease)

        if not self._robots_allowed(task_url):
            return self._skip_robots(lease)

        response = self._fetcher.fetch(task_url)
        archived = archive_body(self._archive_root, response.body)
        request_origin = _origin(task_url)
        retry_after = _parse_retry_after(response.headers, self._clock())
        if retry_after is not None:
            record_origin_cooldown(self._connection, request_origin, retry_after)
        if is_refusal(response.status, response.body):
            reason = (
                f"HTTP {response.status}" if response.status != 200 else "verification challenge"
            )
            record_origin_refusal(self._connection, request_origin, reason)
            self._record_http_failure(
                lease,
                response.status,
                archived,
                Outcome.refused,
                retry=True,
                retry_after=retry_after,
            )
            raise OriginRefusedError(f"origin refused the crawl request: {reason}")

        if response.status != 200:
            outcome = Outcome.not_found if response.status in (404, 410) else Outcome.transient
            self._record_http_failure(
                lease,
                response.status,
                archived,
                outcome,
                retry=outcome is Outcome.transient,
                retry_after=retry_after,
            )
            return WorkerResult(
                lease.id,
                lease.stage,
                outcome,
                response.status,
                archived.object_ref,
            )

        final_url = self._validate_response_url(lease, response.final_url)
        if lease.stage == "category":
            return self._process_listing(lease, response.status, final_url, archived, response.body)
        return self._process_product(lease, response.status, final_url, archived, response.body)

    def _process_listing(
        self,
        lease: TaskLease,
        status: int,
        final_url: str,
        archived: ArchiveObject,
        body: bytes,
    ) -> WorkerResult:
        try:
            page = self._listing_parser(body, final_url)
        except ValueError as exc:
            self._record_category_parse_failure(lease, status, archived, type(exc).__name__)
            return WorkerResult(
                lease.id, lease.stage, Outcome.parse_failed, status, archived.object_ref
            )

        discovered = self._record_listing(lease, page, final_url, status, archived)
        return WorkerResult(
            lease.id,
            lease.stage,
            Outcome.ok,
            status,
            archived.object_ref,
            discovered_count=discovered,
        )

    def _process_product(
        self,
        lease: TaskLease,
        status: int,
        final_url: str,
        archived: ArchiveObject,
        body: bytes,
    ) -> WorkerResult:
        observed_at = self._clock()
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise WorkerError("worker clock must return a timezone-aware datetime")
        try:
            record = self._product_parser(body, final_url, observed_at)
            content_hash = canonical_content_hash(record)
        except ProductParseError as exc:
            self._record_product_terminal(
                lease,
                status,
                archived,
                Outcome.parse_failed,
                error={"kind": "parse_failed", "exception": type(exc).__name__},
            )
            return WorkerResult(
                lease.id, lease.stage, Outcome.parse_failed, status, archived.object_ref
            )
        except (ValidationError, ValueError) as exc:
            self._record_product_terminal(
                lease,
                status,
                archived,
                Outcome.validation_rejected,
                error={"kind": "validation_rejected", "exception": type(exc).__name__},
            )
            return WorkerResult(
                lease.id,
                lease.stage,
                Outcome.validation_rejected,
                status,
                archived.object_ref,
            )

        expected_id = lease.canonical_key
        if record.retailer_product_id != expected_id:
            self._record_product_terminal(
                lease,
                status,
                archived,
                Outcome.validation_rejected,
                error={"kind": "product_id_mismatch"},
            )
            return WorkerResult(
                lease.id,
                lease.stage,
                Outcome.validation_rejected,
                status,
                archived.object_ref,
            )

        self._record_product_terminal(
            lease,
            status,
            archived,
            Outcome.ok,
            record=record,
            content_hash=content_hash,
        )
        return WorkerResult(lease.id, lease.stage, Outcome.ok, status, archived.object_ref)

    def _record_listing(
        self,
        lease: TaskLease,
        page: ListingPage,
        final_url: str,
        status: int,
        archived: ArchiveObject,
    ) -> int:
        if lease.category_id is None:
            raise WorkerError(f"category task {lease.id} has no category ID")

        discovered = 0
        product_tasks: list[NewTask] = []
        with fenced_completion(self._connection, lease):
            for product_id, product_url in sorted(
                zip(page.product_ids, page.product_urls, strict=True)
            ):
                product_db_id = _ensure_product(self._connection, lease, product_id)
                _record_product_url(self._connection, lease, product_db_id, product_url)
                membership = self._connection.execute(
                    """
                    INSERT INTO run_product_membership (
                        retailer_id, run_date, run_id, category_id, product_id
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (run_date, run_id, category_id, product_id) DO NOTHING
                    """,
                    (
                        lease.retailer_id,
                        lease.run_date,
                        lease.run_id,
                        lease.category_id,
                        product_db_id,
                    ),
                )
                discovered += membership.rowcount
                product_tasks.append(
                    NewTask(
                        retailer_id=lease.retailer_id,
                        run_date=lease.run_date,
                        run_id=lease.run_id,
                        stage="product",
                        canonical_key=product_id,
                        url=product_url,
                        original_url=product_url,
                        category_id=lease.category_id,
                        priority=100,
                    )
                )

            next_page_task: tuple[NewTask, ...] = ()
            if page.next_page_url is not None:
                next_page = canonicalize_url(page.next_page_url)
                next_page_task = (
                    NewTask(
                        retailer_id=lease.retailer_id,
                        run_date=lease.run_date,
                        run_id=lease.run_id,
                        stage="category",
                        canonical_key=next_page.key,
                        url=next_page.url,
                        original_url=page.next_page_url,
                        category_id=lease.category_id,
                        priority=20,
                    ),
                )
            enqueue_tasks_in_transaction(
                self._connection,
                (*product_tasks, *next_page_task),
            )

            terminal = page.terminal_evidence is not None and page.next_page_url is None
            stop_reason = (
                "advertised_total_reached"
                if terminal
                else "terminal_signal_missing"
                if page.next_page_url is None
                else None
            )
            result = self._connection.execute(
                """
                UPDATE run_category_coverage
                SET advertised_total = COALESCE(%s, advertised_total),
                    discovered = discovered + %s,
                    pages = pages + 1,
                    last_page = GREATEST(COALESCE(last_page, 1), %s),
                    discovery_complete = discovery_complete OR %s,
                    stop_reason = %s,
                    evidence = evidence || %s
                WHERE retailer_id = %s
                  AND run_date = %s
                  AND run_id = %s
                  AND category_id = %s
                """,
                (
                    page.advertised_total,
                    discovered,
                    _page_number(final_url),
                    terminal,
                    stop_reason,
                    Jsonb(
                        {
                            "last_listing_object_ref": archived.object_ref,
                            "displayed_count": page.displayed_count,
                            "terminal_evidence": page.terminal_evidence,
                        }
                    ),
                    lease.retailer_id,
                    lease.run_date,
                    lease.run_id,
                    lease.category_id,
                ),
            )
            if result.rowcount != 1:
                raise WorkerError(f"category coverage missing for task {lease.id}")
        return discovered

    def _record_product_terminal(
        self,
        lease: TaskLease,
        status: int,
        archived: ArchiveObject,
        outcome: Outcome,
        *,
        record: ProductRecord | None = None,
        content_hash: str | None = None,
        error: Mapping[str, object] | None = None,
    ) -> None:
        product_id = lease.canonical_key
        with fenced_completion(self._connection, lease):
            product_db_id = _ensure_product(self._connection, lease, product_id)
            if record is not None and content_hash is not None:
                canonical_url = canonicalize_url(record.url).url
                _record_product_url(self._connection, lease, product_db_id, canonical_url)
                _write_staged_observation(
                    self._connection,
                    lease,
                    product_db_id,
                    record,
                    content_hash,
                    archived.object_ref,
                )
                if record.issues:
                    error = {
                        "extraction_issues": [
                            issue.model_dump(mode="json") for issue in record.issues
                        ]
                    }
            _upsert_run_product(
                self._connection,
                lease,
                product_db_id,
                outcome,
                attempts=lease.attempts,
                status=status,
                content_hash=content_hash,
                raw_object_ref=archived.object_ref,
                error=error,
            )
            _update_product_coverage(self._connection, lease, product_db_id, outcome)

    def _record_http_failure(
        self,
        lease: TaskLease,
        status: int,
        archived: ArchiveObject,
        outcome: Outcome,
        *,
        retry: bool,
        retry_after: datetime | None,
    ) -> None:
        error = {"kind": outcome.value, "http_status": status}
        context = (
            fenced_failure(
                self._connection,
                lease,
                error=error,
                retry_delay=self._retry_delay,
                retry_after=retry_after,
            )
            if retry
            else fenced_completion(self._connection, lease)
        )
        with context:
            if lease.stage == "product":
                product_id = lease.canonical_key
                product_db_id = _ensure_product(self._connection, lease, product_id)
                _upsert_run_product(
                    self._connection,
                    lease,
                    product_db_id,
                    outcome,
                    attempts=lease.attempts,
                    status=status,
                    raw_object_ref=archived.object_ref,
                    error=error,
                )
                _update_product_coverage(self._connection, lease, product_db_id, outcome)
            else:
                _update_category_failure(
                    self._connection,
                    lease,
                    status=status,
                    archived=archived,
                    outcome=outcome,
                )

    def _record_category_parse_failure(
        self,
        lease: TaskLease,
        status: int,
        archived: ArchiveObject,
        exception_name: str,
    ) -> None:
        with fenced_completion(self._connection, lease):
            result = self._connection.execute(
                """
                UPDATE run_category_coverage
                SET parse_failed = parse_failed + 1,
                    stop_reason = 'parse_failed',
                    evidence = evidence || %s
                WHERE retailer_id = %s AND run_date = %s
                  AND run_id = %s AND category_id = %s
                """,
                (
                    Jsonb(
                        {
                            "last_listing_object_ref": archived.object_ref,
                            "last_http_status": status,
                            "last_error": exception_name,
                        }
                    ),
                    lease.retailer_id,
                    lease.run_date,
                    lease.run_id,
                    lease.category_id,
                ),
            )
            if result.rowcount != 1:
                raise WorkerError(f"category coverage missing for task {lease.id}")

    def _skip_robots(self, lease: TaskLease) -> WorkerResult:
        with fenced_completion(self._connection, lease, final_state="skipped_robots"):
            if lease.stage == "product":
                product_db_id = _ensure_product(self._connection, lease, lease.canonical_key)
                _upsert_run_product(
                    self._connection,
                    lease,
                    product_db_id,
                    Outcome.skipped_robots,
                    attempts=lease.attempts,
                    status=None,
                    raw_object_ref=None,
                    error={"kind": "robots_denied"},
                )
                self._connection.execute(
                    """
                    UPDATE run_category_coverage AS coverage
                    SET stop_reason = 'robots_denied'
                    FROM run_product_membership AS membership
                    WHERE membership.retailer_id = coverage.retailer_id
                      AND membership.run_date = coverage.run_date
                      AND membership.run_id = coverage.run_id
                      AND membership.category_id = coverage.category_id
                      AND membership.product_id = %s
                      AND membership.retailer_id = %s
                      AND membership.run_date = %s
                      AND membership.run_id = %s
                    """,
                    (product_db_id, lease.retailer_id, lease.run_date, lease.run_id),
                )
            else:
                self._set_category_stop_reason(lease, "robots_denied")
        return WorkerResult(lease.id, lease.stage, Outcome.skipped_robots, None, None)

    def _set_category_stop_reason(self, lease: TaskLease, reason: str) -> None:
        result = self._connection.execute(
            """
            UPDATE run_category_coverage
            SET stop_reason = %s
            WHERE retailer_id = %s AND run_date = %s
              AND run_id = %s AND category_id = %s
            """,
            (reason, lease.retailer_id, lease.run_date, lease.run_id, lease.category_id),
        )
        if result.rowcount != 1:
            raise WorkerError(f"category coverage missing for task {lease.id}")

    @staticmethod
    def _validate_task(lease: TaskLease) -> str:
        try:
            canonical = canonicalize_url(lease.url)
        except ValueError as exc:
            raise WorkerError(f"task {lease.id} has an invalid crawl URL") from exc
        if lease.stage == "product":
            if canonical.product_id is None or canonical.product_id != lease.canonical_key:
                raise WorkerError(f"product task {lease.id} key does not match its URL")
        elif lease.stage == "category":
            if canonical.product_id is not None or canonical.key != lease.canonical_key:
                raise WorkerError(f"category task {lease.id} key does not match its URL")
            if lease.category_id is None:
                raise WorkerError(f"category task {lease.id} has no category ID")
        else:
            raise WorkerError(f"unsupported task stage: {lease.stage}")
        return canonical.url

    @staticmethod
    def _validate_response_url(lease: TaskLease, url: str) -> str:
        try:
            canonical = canonicalize_url(url)
        except ValueError as exc:
            raise WorkerError(f"fetcher returned an out-of-scope URL for task {lease.id}") from exc
        if lease.stage == "product" and canonical.product_id != lease.canonical_key:
            raise WorkerError(f"fetcher changed product identity for task {lease.id}")
        if lease.stage == "category" and canonical.product_id is not None:
            raise WorkerError(f"fetcher returned a product URL for category task {lease.id}")
        return canonical.url


def _ensure_product(connection: Connection[Any], lease: TaskLease, product_id: str) -> UUID:
    row = connection.execute(
        """
        INSERT INTO product (retailer_id, retailer_product_id)
        VALUES (%s, %s)
        ON CONFLICT (retailer_id, retailer_product_id) DO UPDATE
        SET retailer_product_id = EXCLUDED.retailer_product_id
        RETURNING id
        """,
        (lease.retailer_id, product_id),
    ).fetchone()
    if row is None or not isinstance(row[0], UUID):
        raise WorkerError(f"could not resolve product identity {product_id}")
    return row[0]


def _record_product_url(
    connection: Connection[Any],
    lease: TaskLease,
    product_db_id: UUID,
    url: str,
) -> None:
    canonical_url = canonicalize_url(url).url
    connection.execute(
        """
        INSERT INTO product_url (
            retailer_id, product_id, url, first_seen_run_id, last_seen_run_id
        )
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (retailer_id, product_id, url) DO UPDATE
        SET last_seen_run_id = EXCLUDED.last_seen_run_id
        """,
        (
            lease.retailer_id,
            product_db_id,
            canonical_url,
            lease.run_id,
            lease.run_id,
        ),
    )


def _upsert_run_product(
    connection: Connection[Any],
    lease: TaskLease,
    product_db_id: UUID,
    outcome: Outcome,
    *,
    attempts: int,
    status: int | None,
    content_hash: str | None = None,
    raw_object_ref: str | None,
    error: Mapping[str, object] | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO run_product (
            retailer_id, run_date, run_id, product_id, outcome, attempts,
            http_status, content_hash, raw_object_ref, error
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (run_date, run_id, product_id) DO UPDATE
        SET outcome = EXCLUDED.outcome,
            checked_at = clock_timestamp(),
            attempts = EXCLUDED.attempts,
            http_status = EXCLUDED.http_status,
            content_hash = EXCLUDED.content_hash,
            raw_object_ref = EXCLUDED.raw_object_ref,
            error = EXCLUDED.error
        """,
        (
            lease.retailer_id,
            lease.run_date,
            lease.run_id,
            product_db_id,
            outcome.value,
            attempts,
            status,
            content_hash,
            raw_object_ref,
            Jsonb(dict(error)) if error is not None else None,
        ),
    )


def _write_staged_observation(
    connection: Connection[Any],
    lease: TaskLease,
    product_db_id: UUID,
    record: ProductRecord,
    content_hash: str,
    raw_object_ref: str,
) -> None:
    data = record.model_dump(mode="json")
    row = connection.execute(
        """
        INSERT INTO staged_observation (
            retailer_id, run_date, run_id, product_id, name, description, brand, ean,
            price, currency, was_price, promo_state, promo_label, category_path,
            seller_name, seller_type, offers, is_available, product_url, image_url,
            attributes, field_sources, content_hash, raw_object_ref
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        ON CONFLICT (run_date, run_id, product_id) DO NOTHING
        RETURNING content_hash
        """,
        (
            lease.retailer_id,
            lease.run_date,
            lease.run_id,
            product_db_id,
            record.name,
            record.description,
            record.brand,
            record.ean,
            record.price,
            record.currency,
            record.was_price,
            record.promo_state.value,
            record.promo_label,
            list(record.category_path),
            record.seller_name,
            record.seller_type.value,
            Jsonb(data["offers"]),
            record.is_available,
            record.url,
            record.image_url,
            Jsonb(record.attributes),
            Jsonb(data["field_sources"]),
            content_hash,
            raw_object_ref,
        ),
    ).fetchone()
    if row is None:
        existing = connection.execute(
            """
            SELECT content_hash
            FROM staged_observation
            WHERE run_date = %s AND run_id = %s AND product_id = %s
            """,
            (lease.run_date, lease.run_id, product_db_id),
        ).fetchone()
        if existing is None or existing[0] != content_hash:
            raise WorkerError("conflicting staged observations for one run and product")


def _update_product_coverage(
    connection: Connection[Any],
    lease: TaskLease,
    product_db_id: UUID,
    outcome: Outcome,
) -> None:
    if outcome is Outcome.ok:
        increments = (1, 1, 1, 1, 0, 0)
    elif outcome is Outcome.parse_failed:
        increments = (1, 0, 0, 0, 0, 1)
    elif outcome is Outcome.validation_rejected:
        increments = (1, 1, 0, 0, 1, 0)
    elif outcome is Outcome.skipped_robots:
        return
    else:
        increments = (0, 0, 0, 0, 1, 0)
    connection.execute(
        """
        UPDATE run_category_coverage AS coverage
        SET fetched = fetched + %s,
            parsed = parsed + %s,
            valid = valid + %s,
            persisted = persisted + %s,
            fetch_failed = fetch_failed + %s,
            parse_failed = parse_failed + %s
        FROM run_product_membership AS membership
        WHERE membership.retailer_id = coverage.retailer_id
          AND membership.run_date = coverage.run_date
          AND membership.run_id = coverage.run_id
          AND membership.category_id = coverage.category_id
          AND membership.product_id = %s
          AND membership.run_id = %s
        """,
        (
            *increments,
            product_db_id,
            lease.run_id,
        ),
    )


def _update_category_failure(
    connection: Connection[Any],
    lease: TaskLease,
    *,
    status: int,
    archived: ArchiveObject,
    outcome: Outcome,
) -> None:
    result = connection.execute(
        """
        UPDATE run_category_coverage
        SET fetch_failed = fetch_failed + 1,
            stop_reason = %s,
            evidence = evidence || %s
        WHERE retailer_id = %s AND run_date = %s
          AND run_id = %s AND category_id = %s
        """,
        (
            outcome.value,
            Jsonb(
                {
                    "last_listing_object_ref": archived.object_ref,
                    "last_http_status": status,
                }
            ),
            lease.retailer_id,
            lease.run_date,
            lease.run_id,
            lease.category_id,
        ),
    )
    if result.rowcount != 1:
        raise WorkerError(f"category coverage missing for task {lease.id}")


def _page_number(url: str) -> int:
    values = [
        value
        for key, value in parse_qsl(urlsplit(url).query, keep_blank_values=True)
        if key.casefold() == "page"
    ]
    if len(values) != 1 or not values[0].isascii() or not values[0].isdigit():
        return 1
    page_number = int(values[0])
    return page_number if page_number > 0 else 1


def _parse_retry_after(
    headers: Mapping[str, str],
    now: datetime,
) -> datetime | None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise WorkerError("worker clock must return a timezone-aware datetime")
    value = next(
        (value.strip() for key, value in headers.items() if key.casefold() == "retry-after"),
        None,
    )
    if not value:
        return None
    if value.isascii() and value.isdigit():
        try:
            return now + timedelta(seconds=int(value))
        except OverflowError:
            return None
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None or retry_at.utcoffset() is None:
        return None
    return retry_at


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"
