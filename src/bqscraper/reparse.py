"""Reprocess retained product-page captures without issuing network requests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus

from bqscraper import __version__
from bqscraper.archive import read_archived_body
from bqscraper.coordinator import CategorySeed, Coordinator, RunSpec
from bqscraper.db.frontier import NewTask, enqueue_tasks_in_transaction
from bqscraper.fetch import FetchResult, FixtureFetcher
from bqscraper.health.rules import GateResult, run_gate
from bqscraper.models import ProductRecord
from bqscraper.parse.offers import PRIMARY_OFFER_POLICY_VERSION
from bqscraper.parse.product import parse_product
from bqscraper.publish import PublicationResult, publish_run
from bqscraper.refusals import is_refusal
from bqscraper.worker import CrawlWorker


class ReparseError(RuntimeError):
    """A source run cannot be safely reprocessed from its retained captures."""


@dataclass(frozen=True)
class ReparseResult:
    source_run_id: UUID
    run_id: UUID
    gate: GateResult
    publication: PublicationResult | None


@dataclass(frozen=True)
class _CapturedProduct:
    product_id: str
    url: str
    body: bytes
    checked_at: datetime


def reparse_published_run(
    connection: Connection[Any],
    source_run_id: UUID,
    *,
    archive_root: Path,
    run_date: date | None = None,
) -> ReparseResult:
    """Create, gate, and publish a new run parsed from one published run's raw PDP captures."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise ReparseError("reparse requires an idle connection")
    with connection.transaction():
        source = _load_source_run(connection, source_run_id)
        if source["status"] != "published":
            raise ReparseError(f"source run {source_run_id} is not published")

        scope = source["scope"]
        if not isinstance(scope, Mapping):
            raise ReparseError("source run scope is not an object")
        definition = scope.get("definition")
        category_specs = scope.get("categories")
        if not isinstance(definition, Mapping) or not isinstance(category_specs, list):
            raise ReparseError("source run scope is missing category definitions")
        categories = _category_seeds(category_specs)
        if not categories:
            raise ReparseError("source run has no categories to reparse")
        coverage = connection.execute(
            """
            SELECT count(*), bool_and(discovery_complete)
            FROM run_category_coverage
            WHERE run_id = %s
            """,
            (source_run_id,),
        ).fetchone()
        if coverage is None or coverage[0] != len(categories) or coverage[1] is not True:
            raise ReparseError("source run discovery is incomplete or inconsistent")

        captures = _load_captured_products(connection, source_run_id, archive_root)
    current_date = run_date or datetime.now(UTC).date()
    spec = RunSpec(
        retailer_id=source["retailer_id"],
        run_date=current_date,
        kind="reparse",
        categories=categories,
        scope=definition,
        robots_hash=source["robots_hash"],
        context_key=source["context_key"],
        parser_version=f"bqscraper-{__version__}",
        offer_policy_version=PRIMARY_OFFER_POLICY_VERSION,
        hash_schema_version=source["hash_schema_version"],
        source_run_id=source_run_id,
    )
    run_id = _create_reparse_run(
        connection,
        spec,
        source_run_id,
        captures,
        archive_root=archive_root,
    )
    gate = run_gate(connection, run_id)
    publication = publish_run(connection, run_id) if gate.status == "passed" else None
    return ReparseResult(source_run_id, run_id, gate, publication)


def _load_source_run(connection: Connection[Any], source_run_id: UUID) -> dict[str, Any]:
    row = connection.execute(
        """
        SELECT retailer_id, status, scope, context_key, robots_hash,
               offer_policy_version, hash_schema_version
        FROM scrape_run
        WHERE id = %s
        """,
        (source_run_id,),
    ).fetchone()
    if row is None:
        raise ReparseError(f"source run {source_run_id} does not exist")
    if row[4] is None:
        raise ReparseError("source run has no recorded robots policy hash")
    return {
        "retailer_id": row[0],
        "status": row[1],
        "scope": row[2],
        "context_key": row[3],
        "robots_hash": row[4],
        "offer_policy_version": int(row[5]),
        "hash_schema_version": int(row[6]),
    }


def _category_seeds(values: list[object]) -> tuple[CategorySeed, ...]:
    categories: list[CategorySeed] = []
    for value in values:
        if not isinstance(value, Mapping):
            raise ReparseError("source run category definition is invalid")
        url = value.get("url")
        name = value.get("name")
        priority = value.get("priority", 10)
        if (
            not isinstance(url, str)
            or not isinstance(name, str)
            or not isinstance(priority, int)
            or isinstance(priority, bool)
        ):
            raise ReparseError("source run category definition is incomplete")
        categories.append(CategorySeed(url, name, priority))
    return tuple(categories)


def _load_captured_products(
    connection: Connection[Any],
    source_run_id: UUID,
    archive_root: Path,
) -> tuple[_CapturedProduct, ...]:
    missing_ledger = connection.execute(
        """
        SELECT count(*)
        FROM run_product_membership AS membership
        LEFT JOIN run_product AS ledger
          ON ledger.run_date = membership.run_date
         AND ledger.run_id = membership.run_id
         AND ledger.product_id = membership.product_id
        WHERE membership.run_id = %s AND ledger.product_id IS NULL
        """,
        (source_run_id,),
    ).fetchone()
    if missing_ledger is None or missing_ledger[0] != 0:
        raise ReparseError("source run has discovered products without recorded outcomes")

    rows = connection.execute(
        """
        SELECT product.retailer_product_id, ledger.outcome, ledger.http_status,
               ledger.checked_at, ledger.raw_object_ref, observation.product_url
        FROM run_product AS ledger
        JOIN product ON product.retailer_id = ledger.retailer_id
                    AND product.id = ledger.product_id
        LEFT JOIN staged_observation AS observation
          ON observation.run_date = ledger.run_date
         AND observation.run_id = ledger.run_id
         AND observation.product_id = ledger.product_id
        WHERE ledger.run_id = %s
          AND EXISTS (
              SELECT 1
              FROM run_product_membership AS membership
              WHERE membership.run_date = ledger.run_date
                AND membership.run_id = ledger.run_id
                AND membership.product_id = ledger.product_id
          )
        ORDER BY product.retailer_product_id
        """,
        (source_run_id,),
    ).fetchall()
    captures: list[_CapturedProduct] = []
    for product_id, outcome, status, checked_at, object_ref, url in rows:
        if outcome != "ok" or status != 200:
            raise ReparseError(f"product {product_id} was not a successful HTTP 200 observation")
        if not isinstance(checked_at, datetime) or checked_at.tzinfo is None:
            raise ReparseError(f"product {product_id} has no timezone-aware capture time")
        if not isinstance(object_ref, str) or not isinstance(url, str):
            raise ReparseError(f"product {product_id} is missing its raw capture or URL")
        body = read_archived_body(archive_root, object_ref)
        if is_refusal(200, body):
            raise ReparseError(f"product {product_id} capture contains an access refusal")
        captures.append(_CapturedProduct(product_id, url, body, checked_at))
    return tuple(captures)


def _create_reparse_run(
    connection: Connection[Any],
    spec: RunSpec,
    source_run_id: UUID,
    captures: tuple[_CapturedProduct, ...],
    *,
    archive_root: Path,
) -> UUID:
    with Coordinator(connection, spec.retailer_id) as coordinator:
        run = coordinator.create_or_resume(spec)
        with connection.transaction():
            connection.execute(
                """
                INSERT INTO run_product_membership (
                    retailer_id, run_date, run_id, category_id, product_id
                )
                SELECT source_membership.retailer_id, %s, %s,
                       source_membership.category_id, source_membership.product_id
                FROM run_product_membership AS source_membership
                WHERE source_membership.run_id = %s
                ON CONFLICT DO NOTHING
                """,
                (run.run_date, run.run_id, source_run_id),
            )
            connection.execute(
                """
                UPDATE run_category_coverage AS current
                SET advertised_total = source.advertised_total,
                    discovered = source.discovered,
                    pages = source.pages,
                    last_page = source.last_page,
                    discovery_complete = source.discovery_complete,
                    stop_reason = source.stop_reason,
                    evidence = source.evidence
                FROM run_category_coverage AS source
                WHERE current.run_id = %s
                  AND source.run_id = %s
                  AND current.category_id = source.category_id
                """,
                (run.run_id, source_run_id),
            )
            connection.execute(
                """
                UPDATE crawl_task
                SET state = 'done'
                WHERE run_id = %s AND stage = 'category' AND state = 'pending'
                """,
                (run.run_id,),
            )
            enqueue_tasks_in_transaction(
                connection,
                (
                    NewTask(
                        retailer_id=spec.retailer_id,
                        run_date=run.run_date,
                        run_id=run.run_id,
                        stage="product",
                        canonical_key=capture.product_id,
                        url=capture.url,
                        original_url=capture.url,
                    )
                    for capture in captures
                ),
            )

        capture_times = {capture.url: capture.checked_at for capture in captures}
        fetcher = FixtureFetcher(
            {
                capture.url: FetchResult(
                    requested_url=capture.url,
                    final_url=capture.url,
                    status=200,
                    headers={"Content-Type": "text/html"},
                    body=capture.body,
                )
                for capture in captures
            }
        )

        def reparse_product(body: bytes, url: str, _observed_at: datetime) -> ProductRecord:
            captured_at = capture_times.get(url)
            if captured_at is None:
                raise ReparseError(f"no source capture time for {url}")
            return parse_product(body, url, captured_at)

        worker = CrawlWorker(
            connection,
            run_id=run.run_id,
            fetcher=fetcher,
            archive_root=archive_root,
            robots_allowed=lambda _url: True,
            product_parser=reparse_product,
        )
        while worker.process_one() is not None:
            pass

        with connection.transaction():
            connection.execute(
                """
                UPDATE run_product AS target
                SET checked_at = source.checked_at
                FROM run_product AS source
                WHERE target.run_id = %s
                  AND source.run_id = %s
                  AND target.product_id = source.product_id
                """,
                (run.run_id, source_run_id),
            )
        coordinator.collect(run.run_id)
    return run.run_id
