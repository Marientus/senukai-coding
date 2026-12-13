"""SQL-backed rule evaluation and the immutable acceptance gate."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from bqscraper.models import Outcome
from bqscraper.values import is_valid_gtin

CheckStatus = Literal["passed", "failed", "warning", "skipped", "error"]
ExecutionStatus = Literal["passed", "failed"]


class RuleCheckError(RuntimeError):
    """A rule check or gate cannot safely evaluate the requested run."""


@dataclass(frozen=True)
class CheckResult:
    name: str
    blocking: bool
    status: CheckStatus
    metric: Decimal | None
    threshold: Decimal | None
    details: Mapping[str, object]


@dataclass(frozen=True)
class GateResult:
    execution_id: UUID
    run_id: UUID
    status: ExecutionStatus
    required_checks: tuple[str, ...]
    results: tuple[CheckResult, ...]


@dataclass(frozen=True)
class RuleThresholds:
    completeness_pct: Decimal = Decimal("99")
    image_fill_pct: Decimal = Decimal("90")
    category_path_fill_pct: Decimal = Decimal("50")
    max_fill_drift_pp: Decimal = Decimal("10")
    max_invalid_type_pct: Decimal = Decimal("1")
    max_price_anomaly_pct: Decimal = Decimal("1")
    max_price_display_mismatch_pct: Decimal = Decimal("1")
    min_discovery_reconciliation_pct: Decimal = Decimal("98")
    max_discovery_reconciliation_pct: Decimal = Decimal("102")
    min_observation_coverage_pct: Decimal = Decimal("97")
    max_volume_drift_pct: Decimal = Decimal("20")
    min_promo_price_parse_pct: Decimal = Decimal("95")
    max_promo_unknown_pct: Decimal = Decimal("2")
    max_price_change_warning_pct: Decimal = Decimal("30")
    max_gone_warning_pct: Decimal = Decimal("10")
    max_refusal_warning_pct: Decimal = Decimal("5")
    max_fallback_warning_pct: Decimal = Decimal("2")
    max_price: Decimal = Decimal("50000")
    max_discount_pct: Decimal = Decimal("90")

    def __post_init__(self) -> None:
        values = {field_name: value for field_name, value in vars(self).items()}
        if any(not value.is_finite() for value in values.values()):
            raise ValueError("rule thresholds must be finite")
        bounded_pct = (
            "completeness_pct",
            "image_fill_pct",
            "category_path_fill_pct",
            "max_fill_drift_pp",
            "max_invalid_type_pct",
            "max_price_anomaly_pct",
            "max_price_display_mismatch_pct",
            "min_discovery_reconciliation_pct",
            "min_observation_coverage_pct",
            "max_volume_drift_pct",
            "min_promo_price_parse_pct",
            "max_promo_unknown_pct",
            "max_price_change_warning_pct",
            "max_gone_warning_pct",
            "max_refusal_warning_pct",
            "max_fallback_warning_pct",
            "max_discount_pct",
        )
        if any(not Decimal(0) <= values[name] <= Decimal(100) for name in bounded_pct):
            raise ValueError("percentage thresholds must be between 0 and 100")
        if self.max_discovery_reconciliation_pct < self.min_discovery_reconciliation_pct:
            raise ValueError("maximum discovery reconciliation must meet or exceed its minimum")
        if self.max_price <= 0:
            raise ValueError("max_price must be positive")


@dataclass(frozen=True)
class ProductFacts:
    product_id: UUID
    retailer_product_id: str
    outcome: str | None
    name: str | None
    brand: str | None
    ean: str | None
    price: Decimal | None
    currency: str | None
    was_price: Decimal | None
    promo_state: str | None
    promo_label: str | None
    category_path: tuple[str, ...]
    seller_name: str | None
    seller_type: str | None
    offers: tuple[Mapping[str, object], ...]
    is_available: bool | None
    product_url: str | None
    image_url: str | None
    field_sources: Mapping[str, str]
    content_hash: str | None
    price_display_mismatch: bool = False
    source_mismatches: tuple[str, ...] = ()


@dataclass(frozen=True)
class CategoryFacts:
    category_id: UUID
    url: str
    name: str
    advertised_total: int | None
    discovered: int
    fetched: int
    parsed: int
    valid: int
    persisted: int
    fetch_failed: int
    parse_failed: int
    rejected: int
    pages: int
    discovery_complete: bool
    stop_reason: str | None


@dataclass(frozen=True)
class RuleSnapshot:
    run_id: UUID
    retailer_id: UUID
    run_date: date
    kind: str
    scope_hash: str
    context_key: str
    offer_policy_version: int
    hash_schema_version: int
    baseline_run_id: UUID | None
    products: tuple[ProductFacts, ...]
    member_ids: frozenset[UUID]
    categories: tuple[CategoryFacts, ...]
    task_counts: Mapping[tuple[str, str], int]
    baseline_products: Mapping[UUID, ProductFacts] | None
    baseline_member_ids: frozenset[UUID] | None
    baseline_error: str | None


def evaluate_rules(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds = RuleThresholds(),
) -> tuple[CheckResult, ...]:
    """Evaluate every registered rule against one consistent run snapshot."""
    return tuple(
        check(snapshot, thresholds)
        for check in (
            _check_completeness,
            _check_field_fill,
            _check_fill_drift,
            _check_type_format,
            _check_plausibility,
            _check_price_display,
            _check_source_consistency,
            _check_offer_uniqueness,
            _check_discovery_complete,
            _check_discovery_reconciliation,
            _check_observation_coverage,
            _check_baseline_integrity,
            _check_volume_drift,
            _check_promotion_quality,
            _check_change_sanity,
            _check_scraper_health,
            _check_canary_integrity,
        )
    )


REQUIRED_RULE_CHECKS = (
    "completeness",
    "field_fill",
    "fill_rate_drift",
    "type_format",
    "plausibility",
    "price_display",
    "source_consistency",
    "offer_uniqueness",
    "discovery_complete",
    "discovery_reconciliation",
    "observation_coverage",
    "baseline_integrity",
    "volume_drift",
    "promotion_quality",
    "change_sanity",
    "scraper_health",
    "canary_integrity",
)


def run_gate(
    connection: Connection[Any],
    run_id: UUID,
    *,
    thresholds: RuleThresholds = RuleThresholds(),
    required_checks: Sequence[str] = REQUIRED_RULE_CHECKS,
    quarantine_records: bool = False,
) -> GateResult:
    """Evaluate and persist the gate, then accept or reject the frozen run atomically."""
    names = tuple(required_checks)
    if not names or any(not name.strip() for name in names) or len(set(names)) != len(names):
        raise ValueError("required_checks must contain unique, non-empty names")
    if quarantine_records and "record_quality" not in names:
        names += ("record_quality",)

    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RuleCheckError("gate execution requires an idle connection")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        run = _lock_collected_run(connection, run_id)
        snapshot = _load_snapshot(connection, run_id, run)
        evaluated = list(evaluate_rules(snapshot, thresholds))
        if quarantine_records:
            failures = _record_failures(snapshot, thresholds)
            for product_id, reasons in failures.items():
                connection.execute(
                    """
                    INSERT INTO quarantined_product (
                        retailer_id, run_date, run_id, product_id, reasons
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        snapshot.retailer_id,
                        snapshot.run_date,
                        run_id,
                        product_id,
                        Jsonb(reasons),
                    ),
                )
            clean = replace(
                snapshot,
                products=tuple(p for p in snapshot.products if p.product_id not in failures),
            )
            clean_results = {
                result.name: result
                for result in (check(clean, thresholds) for check in _RECORD_CHECKS)
            }
            evaluated = [clean_results.get(result.name, result) for result in evaluated]
            healthy = sum(p.outcome == "ok" for p in clean.products)
            metric = _percent(healthy, len(snapshot.member_ids)) or Decimal(0)
            evaluated.append(
                CheckResult(
                    "record_quality",
                    True,
                    "passed"
                    if healthy > 0 and metric >= thresholds.min_observation_coverage_pct
                    else "failed",
                    metric,
                    thresholds.min_observation_coverage_pct,
                    {
                        "healthy_products": healthy,
                        "quarantined_products": len(failures),
                        "discovered_products": len(snapshot.member_ids),
                        "policy": "healthy coverage uses the observation coverage minimum",
                    },
                )
            )
        result_by_name = {result.name: result for result in evaluated}

        for name in names:
            if name not in result_by_name:
                missing = CheckResult(
                    name=name,
                    blocking=True,
                    status="error",
                    metric=None,
                    threshold=None,
                    details={"reason": "required_check_missing"},
                )
                evaluated.append(missing)
                result_by_name[name] = missing

        required_checks_ran = all(
            name in result_by_name and result_by_name[name].status not in ("error", "skipped")
            for name in names
        )
        no_blocking_failures = not any(
            result.blocking and result.status in ("failed", "error", "skipped")
            for result in evaluated
        )
        accepted = required_checks_ran and no_blocking_failures
        execution_status: ExecutionStatus = "passed" if accepted else "failed"
        execution_id = uuid4()
        connection.execute(
            """
            INSERT INTO check_execution (
                id, retailer_id, run_date, run_id, kind, status, required_checks
            )
            VALUES (%s, %s, %s, %s, 'gate', 'running', %s)
            """,
            (
                execution_id,
                snapshot.retailer_id,
                snapshot.run_date,
                run_id,
                list(names),
            ),
        )
        for result in evaluated:
            connection.execute(
                """
                INSERT INTO check_result (
                    execution_id, layer, check_name, blocking, status, metric, threshold, details
                )
                VALUES (%s, 'rule', %s, %s, %s, %s, %s, %s)
                """,
                (
                    execution_id,
                    result.name,
                    result.blocking,
                    result.status,
                    result.metric,
                    result.threshold,
                    Jsonb(dict(result.details)),
                ),
            )
        connection.execute(
            """
            UPDATE check_execution
            SET status = %s, finished_at = clock_timestamp()
            WHERE id = %s AND status = 'running'
            """,
            (execution_status, execution_id),
        )
        updated = connection.execute(
            """
            UPDATE scrape_run
            SET gate_check_execution_id = %s,
                status = %s,
                decided_at = clock_timestamp()
            WHERE id = %s
              AND retailer_id = %s
              AND status = 'collected'
              AND coordinator_generation = %s
            """,
            (
                execution_id,
                "accepted" if accepted else "rejected",
                run_id,
                snapshot.retailer_id,
                run[3],
            ),
        )
        if updated.rowcount != 1:
            raise RuleCheckError(f"run {run_id} changed during gate evaluation")

    return GateResult(
        execution_id=execution_id,
        run_id=run_id,
        status=execution_status,
        required_checks=names,
        results=tuple(evaluated),
    )


def _lock_collected_run(
    connection: Connection[Any],
    run_id: UUID,
) -> tuple[Any, ...]:
    owner = connection.execute(
        """
        SELECT coordinator_generation
        FROM retailer
        WHERE id = (SELECT retailer_id FROM scrape_run WHERE id = %s)
        FOR UPDATE
        """,
        (run_id,),
    ).fetchone()
    if owner is None:
        raise RuleCheckError(f"run {run_id} does not exist")
    run = connection.execute(
        """
        SELECT retailer_id, run_date, status, coordinator_generation,
               baseline_run_id, scope_hash, context_key,
               offer_policy_version, hash_schema_version, kind
        FROM scrape_run
        WHERE id = %s
        FOR UPDATE
        """,
        (run_id,),
    ).fetchone()
    if run is None:
        raise RuleCheckError(f"run {run_id} does not exist")
    if run[2] != "collected" or int(run[3]) != int(owner[0]):
        raise RuleCheckError(f"run {run_id} must be current and collected before gate checks")
    return tuple(run)


def _load_snapshot(
    connection: Connection[Any],
    run_id: UUID,
    run: tuple[Any, ...],
) -> RuleSnapshot:
    retailer_id = run[0]
    run_date = run[1]
    products = _load_current_products(connection, retailer_id, run_date, run_id)
    member_ids = frozenset(
        row[0]
        for row in connection.execute(
            """
            SELECT DISTINCT product_id
            FROM run_product_membership
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
            """,
            (retailer_id, run_date, run_id),
        ).fetchall()
    )
    categories = tuple(
        CategoryFacts(
            category_id=row[0],
            url=row[1],
            name=row[2],
            advertised_total=row[3],
            discovered=row[4],
            fetched=row[5],
            parsed=row[6],
            valid=row[7],
            persisted=row[8],
            fetch_failed=row[9],
            parse_failed=row[10],
            rejected=row[11],
            pages=row[12],
            discovery_complete=row[13],
            stop_reason=row[14],
        )
        for row in connection.execute(
            """
            SELECT coverage.category_id, category.url, category.name,
                   coverage.advertised_total, coverage.discovered, coverage.fetched,
                   coverage.parsed, coverage.valid, coverage.persisted,
                   coverage.fetch_failed, coverage.parse_failed, coverage.rejected,
                   coverage.pages, coverage.discovery_complete, coverage.stop_reason
            FROM run_category_coverage AS coverage
            JOIN category ON category.id = coverage.category_id
            WHERE coverage.retailer_id = %s
              AND coverage.run_date = %s
              AND coverage.run_id = %s
            ORDER BY coverage.category_id
            """,
            (retailer_id, run_date, run_id),
        ).fetchall()
    )
    task_counts = {
        (row[0], row[1]): int(row[2])
        for row in connection.execute(
            """
            SELECT stage, state, count(*)
            FROM crawl_task
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
            GROUP BY stage, state
            """,
            (retailer_id, run_date, run_id),
        ).fetchall()
    }

    baseline_products: Mapping[UUID, ProductFacts] | None = None
    baseline_member_ids: frozenset[UUID] | None = None
    baseline_error: str | None = None
    if run[4] is not None:
        baseline_products, baseline_member_ids, baseline_error = _load_baseline(
            connection,
            retailer_id=retailer_id,
            baseline_run_id=run[4],
            scope_hash=run[5],
            context_key=run[6],
            offer_policy_version=run[7],
            hash_schema_version=run[8],
        )

    return RuleSnapshot(
        run_id=run_id,
        retailer_id=retailer_id,
        run_date=run_date,
        kind=run[9],
        scope_hash=run[5],
        context_key=run[6],
        offer_policy_version=run[7],
        hash_schema_version=run[8],
        baseline_run_id=run[4],
        products=products,
        member_ids=member_ids,
        categories=categories,
        task_counts=task_counts,
        baseline_products=baseline_products,
        baseline_member_ids=baseline_member_ids,
        baseline_error=baseline_error,
    )


def _load_current_products(
    connection: Connection[Any],
    retailer_id: UUID,
    run_date: date,
    run_id: UUID,
) -> tuple[ProductFacts, ...]:
    rows = connection.execute(
        """
        WITH product_ids AS (
            SELECT product_id
            FROM run_product_membership
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
            UNION
            SELECT product_id
            FROM run_product
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
        )
        SELECT product_ids.product_id, product.retailer_product_id, ledger.outcome,
               observation.name, observation.brand, observation.ean, observation.price,
               observation.currency, observation.was_price, observation.promo_state,
               observation.promo_label, observation.category_path, observation.seller_name,
               observation.seller_type, observation.offers, observation.is_available,
               observation.product_url, observation.image_url, observation.field_sources,
               observation.content_hash,
               COALESCE(ledger.error -> 'extraction_issues', '[]'::jsonb)
                   @> '[{"code": "price_display_mismatch"}]'::jsonb,
               jsonb_path_query_array(COALESCE(ledger.error, '{}'::jsonb),
                   '$.extraction_issues[*] ? (@.code == "source_mismatch").field')
        FROM product_ids
        JOIN product ON product.id = product_ids.product_id
        LEFT JOIN run_product AS ledger
          ON ledger.retailer_id = %s AND ledger.run_date = %s
         AND ledger.run_id = %s AND ledger.product_id = product_ids.product_id
        LEFT JOIN staged_observation AS observation
          ON observation.retailer_id = %s AND observation.run_date = %s
         AND observation.run_id = %s AND observation.product_id = product_ids.product_id
        ORDER BY product_ids.product_id
        """,
        (
            retailer_id,
            run_date,
            run_id,
            retailer_id,
            run_date,
            run_id,
            retailer_id,
            run_date,
            run_id,
            retailer_id,
            run_date,
            run_id,
        ),
    ).fetchall()
    return tuple(_product_from_row(row) for row in rows)


def _load_baseline(
    connection: Connection[Any],
    *,
    retailer_id: UUID,
    baseline_run_id: UUID,
    scope_hash: str,
    context_key: str,
    offer_policy_version: int,
    hash_schema_version: int,
) -> tuple[Mapping[UUID, ProductFacts], frozenset[UUID], str | None]:
    baseline = connection.execute(
        """
        SELECT run_date, status, scope_hash, context_key,
               offer_policy_version, hash_schema_version
        FROM scrape_run
        WHERE retailer_id = %s AND id = %s
        """,
        (retailer_id, baseline_run_id),
    ).fetchone()
    if baseline is None:
        return {}, frozenset(), "baseline_run_missing"
    if (
        baseline[1] != "published"
        or baseline[2] != scope_hash
        or baseline[3] != context_key
        or baseline[4] != offer_policy_version
        or baseline[5] != hash_schema_version
    ):
        return {}, frozenset(), "baseline_run_incompatible"

    member_rows = connection.execute(
        """
        SELECT DISTINCT product_id
        FROM run_product_membership
        WHERE retailer_id = %s AND run_date = %s AND run_id = %s
        """,
        (retailer_id, baseline[0], baseline_run_id),
    ).fetchall()
    member_ids = frozenset(row[0] for row in member_rows)
    rows = connection.execute(
        """
        WITH product_ids AS (
            SELECT DISTINCT product_id
            FROM run_product_membership
            WHERE retailer_id = %s AND run_date = %s AND run_id = %s
        )
        SELECT product_ids.product_id, product.retailer_product_id, ledger.outcome,
               COALESCE(current_version.name, resolved_version.name),
               COALESCE(current_version.brand, resolved_version.brand),
               COALESCE(current_version.ean, resolved_version.ean),
               COALESCE(current_version.price, resolved_version.price),
               COALESCE(current_version.currency, resolved_version.currency),
               COALESCE(current_version.was_price, resolved_version.was_price),
               COALESCE(current_version.promo_state, resolved_version.promo_state),
               COALESCE(current_version.promo_label, resolved_version.promo_label),
               COALESCE(current_version.category_path, resolved_version.category_path),
               COALESCE(current_version.seller_name, resolved_version.seller_name),
               COALESCE(current_version.seller_type, resolved_version.seller_type),
               COALESCE(current_version.offers, resolved_version.offers),
               COALESCE(current_version.is_available, resolved_version.is_available),
               COALESCE(current_version.product_url, resolved_version.product_url),
               COALESCE(current_version.image_url, resolved_version.image_url),
               COALESCE(current_version.field_sources, resolved_version.field_sources),
               COALESCE(current_version.content_hash, resolved_version.content_hash),
               false, '[]'::jsonb
        FROM product_ids
        JOIN product ON product.id = product_ids.product_id
        LEFT JOIN run_product AS ledger
          ON ledger.retailer_id = %s AND ledger.run_date = %s
         AND ledger.run_id = %s AND ledger.product_id = product_ids.product_id
        LEFT JOIN product_version AS current_version
          ON current_version.retailer_id = %s AND current_version.run_date = %s
         AND current_version.run_id = %s AND current_version.product_id = product_ids.product_id
        LEFT JOIN product_version AS resolved_version
          ON resolved_version.retailer_id = %s
         AND resolved_version.run_date = ledger.version_run_date
         AND resolved_version.run_id = ledger.version_run_id
         AND resolved_version.product_id = product_ids.product_id
        WHERE NOT EXISTS (
            SELECT 1 FROM quarantined_product AS quarantine
            WHERE quarantine.run_id = %s
              AND quarantine.product_id = product_ids.product_id
        )
        ORDER BY product_ids.product_id
        """,
        (
            retailer_id,
            baseline[0],
            baseline_run_id,
            retailer_id,
            baseline[0],
            baseline_run_id,
            retailer_id,
            baseline[0],
            baseline_run_id,
            retailer_id,
            baseline_run_id,
        ),
    ).fetchall()
    products = tuple(_product_from_row(row) for row in rows)
    error = None
    # A listed product whose page failed (e.g. 404) legitimately has no version; a fetched or
    # unaccounted-for member without one means the published baseline is corrupt.
    if any(
        product.outcome in (None, Outcome.ok.value) and product.content_hash is None
        for product in products
    ):
        error = "baseline_product_version_missing"
    return {product.product_id: product for product in products}, member_ids, error


def _product_from_row(row: tuple[Any, ...]) -> ProductFacts:
    offers = row[14] or ()
    field_sources = row[18] or {}
    return ProductFacts(
        product_id=row[0],
        retailer_product_id=row[1],
        outcome=row[2],
        name=row[3],
        brand=row[4],
        ean=row[5],
        price=row[6],
        currency=row[7],
        was_price=row[8],
        promo_state=row[9],
        promo_label=row[10],
        category_path=tuple(row[11] or ()),
        seller_name=row[12],
        seller_type=row[13],
        offers=tuple(_mapping(offer) for offer in offers),
        is_available=row[15],
        product_url=row[16],
        image_url=row[17],
        field_sources={str(key): str(value) for key, value in _mapping(field_sources).items()},
        content_hash=row[19],
        price_display_mismatch=bool(row[20]),
        source_mismatches=tuple(row[21]),
    )


def _check_completeness(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    denominator = len(snapshot.products)
    complete = [
        product
        for product in snapshot.products
        if product.outcome == Outcome.ok.value
        and bool(product.retailer_product_id)
        and bool(product.name and product.name.strip())
        and _allowed_url(product.product_url, {"www.diy.com"})
        and product.is_available is not None
        and (
            _confirmed_unavailable(product)
            or (
                product.price is not None
                and product.price > 0
                and product.currency == "GBP"
                and product.seller_type in {"first_party", "marketplace"}
            )
        )
    ]
    metric = _percent(len(complete), denominator) or Decimal(0)
    status: CheckStatus = (
        "passed" if denominator > 0 and metric >= thresholds.completeness_pct else "failed"
    )
    return CheckResult(
        "completeness",
        True,
        status,
        metric,
        thresholds.completeness_pct,
        {
            "discovered_products": denominator,
            "complete_products": len(complete),
            "missing_or_invalid": denominator - len(complete),
        },
    )


def _confirmed_unavailable(product: ProductFacts) -> bool:
    return (
        product.is_available is False
        and bool(product.offers)
        and all(offer.get("availability") == "out_of_stock" for offer in product.offers)
    )


def _check_field_fill(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    fields = {
        "image_url": (
            lambda product: bool(product.image_url and product.image_url.strip()),
            thresholds.image_fill_pct,
        ),
        "category_path": (
            lambda product: bool(product.category_path),
            thresholds.category_path_fill_pct,
        ),
    }
    rates = {
        name: _percent(
            sum(predicate(product) for product in snapshot.products),
            len(snapshot.products),
        )
        or Decimal(0)
        for name, (predicate, _) in fields.items()
    }
    failed = [name for name, (_, threshold) in fields.items() if rates[name] < threshold]
    return CheckResult(
        "field_fill",
        True,
        "failed" if failed else "passed",
        Decimal(len(failed)),
        Decimal(0),
        {
            "fill_pct": {name: _decimal_text(rate) for name, rate in rates.items()},
            "minimum_pct": {
                name: _decimal_text(threshold) for name, (_, threshold) in fields.items()
            },
            "failed_fields": failed,
        },
    )


def _check_fill_drift(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    if snapshot.baseline_run_id is None:
        return _not_applicable(
            "fill_rate_drift",
            "no_comparable_baseline",
            thresholds.max_fill_drift_pp,
        )
    if snapshot.baseline_error is not None:
        return _error("fill_rate_drift", snapshot.baseline_error)
    baseline = snapshot.baseline_products or {}
    fields = ("image_url", "category_path")
    current_rates = {field: _field_fill_rate(snapshot.products, field) for field in fields}
    baseline_rates = {field: _field_fill_rate(tuple(baseline.values()), field) for field in fields}
    drift = {field: abs(current_rates[field] - baseline_rates[field]) for field in fields}
    maximum = max(drift.values(), default=Decimal(0))
    failed = maximum > thresholds.max_fill_drift_pp
    return CheckResult(
        "fill_rate_drift",
        True,
        "failed" if failed else "passed",
        maximum,
        thresholds.max_fill_drift_pp,
        {
            "current_pct": {field: _decimal_text(value) for field, value in current_rates.items()},
            "baseline_pct": {
                field: _decimal_text(value) for field, value in baseline_rates.items()
            },
            "absolute_drift_pp": {field: _decimal_text(value) for field, value in drift.items()},
        },
    )


def _check_type_format(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    invalid: list[str] = []
    for product in snapshot.products:
        if product.currency is not None and product.currency != "GBP":
            invalid.append(product.retailer_product_id)
            continue
        if product.ean is not None and not is_valid_gtin(product.ean):
            invalid.append(product.retailer_product_id)
            continue
        if product.product_url is not None and not _allowed_url(
            product.product_url, {"www.diy.com"}
        ):
            invalid.append(product.retailer_product_id)
            continue
        if product.image_url is not None and not _allowed_url(
            product.image_url, {"www.diy.com", "media.diy.com"}
        ):
            invalid.append(product.retailer_product_id)
    metric = _percent(len(invalid), len(snapshot.products)) or Decimal(0)
    return CheckResult(
        "type_format",
        True,
        "failed" if metric > thresholds.max_invalid_type_pct else "passed",
        metric,
        thresholds.max_invalid_type_pct,
        {
            "invalid_products": len(invalid),
            "invalid_product_ids": invalid[:20],
            "ean_is_optional": True,
        },
    )


def _check_plausibility(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    anomalies: dict[str, int] = {
        "price_out_of_range": 0,
        "was_price_not_above_price": 0,
        "discount_above_maximum": 0,
        "invalid_name": 0,
    }
    anomalous_products: set[str] = set()
    html_pattern = re.compile(r"<[^>]*>|&(?:#[0-9]+|#x[0-9a-f]+|[a-z][a-z0-9]+);", re.I)
    for product in snapshot.products:
        if product.price is not None and (
            product.price <= 0 or product.price >= thresholds.max_price
        ):
            anomalies["price_out_of_range"] += 1
            anomalous_products.add(product.retailer_product_id)
        if product.was_price is not None and product.price is not None:
            if product.was_price <= product.price:
                anomalies["was_price_not_above_price"] += 1
                anomalous_products.add(product.retailer_product_id)
            elif product.was_price > 0:
                discount = (product.was_price - product.price) * 100 / product.was_price
                if discount > thresholds.max_discount_pct:
                    anomalies["discount_above_maximum"] += 1
                    anomalous_products.add(product.retailer_product_id)
        if product.name is not None and (
            not 1 <= len(product.name) <= 300 or html_pattern.search(product.name)
        ):
            anomalies["invalid_name"] += 1
            anomalous_products.add(product.retailer_product_id)
    metric = _percent(len(anomalous_products), len(snapshot.products)) or Decimal(0)
    return CheckResult(
        "plausibility",
        False,
        "warning" if metric > thresholds.max_price_anomaly_pct else "passed",
        metric,
        thresholds.max_price_anomaly_pct,
        {
            "anomalies": anomalies,
            "anomalous_products": len(anomalous_products),
            "anomalous_product_ids": sorted(anomalous_products)[:20],
        },
    )


def _check_price_display(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    mismatched = sorted(
        product.retailer_product_id
        for product in snapshot.products
        if product.price_display_mismatch
    )
    metric = _percent(len(mismatched), len(snapshot.products)) or Decimal(0)
    return CheckResult(
        "price_display",
        True,
        "failed" if metric > thresholds.max_price_display_mismatch_pct else "passed",
        metric,
        thresholds.max_price_display_mismatch_pct,
        {"mismatched_products": len(mismatched), "mismatched_product_ids": mismatched[:20]},
    )


def _check_source_consistency(
    snapshot: RuleSnapshot,
    _thresholds: RuleThresholds,
) -> CheckResult:
    mismatched: list[str] = []
    by_field: Counter[str] = Counter()
    for product in snapshot.products:
        if product.source_mismatches:
            mismatched.append(product.retailer_product_id)
            by_field.update(set(product.source_mismatches))
    return CheckResult(
        "source_consistency",
        False,
        "warning" if mismatched else "passed",
        Decimal(len(mismatched)),
        None,
        {"mismatches_by_field": dict(by_field), "mismatched_product_ids": sorted(mismatched)[:20]},
    )


def _check_offer_uniqueness(
    snapshot: RuleSnapshot,
    _thresholds: RuleThresholds,
) -> CheckResult:
    duplicate_groups = 0
    affected_products: list[str] = []
    for product in snapshot.products:
        counts = Counter(
            str(offer.get("offer_key"))
            for offer in product.offers
            if offer.get("offer_key") is not None
        )
        duplicates = sum(count - 1 for count in counts.values() if count > 1)
        if duplicates:
            duplicate_groups += duplicates
            affected_products.append(product.retailer_product_id)
    return CheckResult(
        "offer_uniqueness",
        True,
        "failed" if duplicate_groups else "passed",
        Decimal(duplicate_groups),
        Decimal(0),
        {
            "duplicate_offer_keys": duplicate_groups,
            "affected_product_ids": affected_products[:20],
            "product_identity_uniqueness": "enforced_by_database_constraint",
        },
    )


_RECORD_CHECKS = (
    _check_completeness,
    _check_type_format,
    _check_plausibility,
    _check_price_display,
    _check_offer_uniqueness,
)


def _record_failures(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> dict[UUID, list[dict[str, object]]]:
    failures: dict[UUID, list[dict[str, object]]] = {}
    for product in snapshot.products:
        reasons: list[dict[str, object]] = []
        if product.outcome in ("parse_failed", "validation_rejected"):
            reasons.append({"check": "extraction", "outcome": product.outcome})
        elif product.outcome == "ok":
            single = replace(snapshot, products=(product,))
            for check in _RECORD_CHECKS:
                result = check(single, thresholds)
                invalid = (
                    result.metric != Decimal(100)
                    if result.name == "completeness"
                    else bool(result.metric)
                )
                if invalid:
                    reasons.append({"check": result.name, "details": dict(result.details)})
        if reasons:
            failures[product.product_id] = reasons
    return failures


def _check_discovery_complete(
    snapshot: RuleSnapshot,
    _thresholds: RuleThresholds,
) -> CheckResult:
    incomplete = [
        category.url
        for category in snapshot.categories
        if not category.discovery_complete
        or category.stop_reason
        in {
            "robots_denied",
            "not_found",
            "refused",
            "transient",
            "parse_failed",
            "terminal_signal_missing",
        }
    ]
    failed_tasks = sum(
        count
        for (stage, state), count in snapshot.task_counts.items()
        if stage == "category" and state in {"failed_terminal", "skipped_robots"}
    )
    passed = bool(snapshot.categories) and not incomplete and failed_tasks == 0
    return CheckResult(
        "discovery_complete",
        True,
        "passed" if passed else "failed",
        Decimal(len(snapshot.categories) - len(incomplete)) if snapshot.categories else Decimal(0),
        Decimal(len(snapshot.categories)) if snapshot.categories else Decimal(1),
        {
            "category_count": len(snapshot.categories),
            "incomplete_categories": incomplete,
            "failed_or_skipped_category_tasks": failed_tasks,
        },
    )


def _check_discovery_reconciliation(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    ratios: dict[str, Decimal] = {}
    failed: list[str] = []
    for category in snapshot.categories:
        if category.advertised_total is None:
            continue
        if category.advertised_total == 0:
            ratio = Decimal(100)
        else:
            ratio = _percent(category.discovered, category.advertised_total) or Decimal(0)
        ratios[category.url] = ratio
        out_of_range = (category.advertised_total == 0 and category.discovered > 0) or not (
            thresholds.min_discovery_reconciliation_pct
            <= ratio
            <= thresholds.max_discovery_reconciliation_pct
        )
        if out_of_range:
            failed.append(category.url)
    if not ratios:
        return _not_applicable(
            "discovery_reconciliation",
            "no_advertised_totals",
            thresholds.min_discovery_reconciliation_pct,
        )
    return CheckResult(
        "discovery_reconciliation",
        True,
        "failed" if failed else "passed",
        Decimal(len(failed)),
        Decimal(0),
        {
            "discovered_pct_by_category": {
                url: _decimal_text(ratio) for url, ratio in ratios.items()
            },
            "minimum_pct": _decimal_text(thresholds.min_discovery_reconciliation_pct),
            "maximum_pct": _decimal_text(thresholds.max_discovery_reconciliation_pct),
            "out_of_range_categories": failed,
            "zero_advertised_total_with_discoveries": [
                category.url
                for category in snapshot.categories
                if category.advertised_total == 0 and category.discovered > 0
            ],
        },
    )


def _check_observation_coverage(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    ratios: dict[str, Decimal] = {}
    failed: list[str] = []
    for category in snapshot.categories:
        if category.discovered == 0:
            ratio = Decimal(100) if category.discovery_complete else Decimal(0)
        else:
            ratio = _percent(category.persisted, category.discovered) or Decimal(0)
        ratios[category.url] = ratio
        if ratio < thresholds.min_observation_coverage_pct:
            failed.append(category.url)
    minimum = min(ratios.values(), default=Decimal(0))
    return CheckResult(
        "observation_coverage",
        True,
        "failed" if failed or not ratios else "passed",
        minimum,
        thresholds.min_observation_coverage_pct,
        {
            "persisted_pct_by_category": {
                url: _decimal_text(ratio) for url, ratio in ratios.items()
            },
            "rejected_by_category": {
                category.url: category.rejected for category in snapshot.categories
            },
            "fetch_failed_by_category": {
                category.url: category.fetch_failed for category in snapshot.categories
            },
        },
    )


def _check_baseline_integrity(
    snapshot: RuleSnapshot,
    _thresholds: RuleThresholds,
) -> CheckResult:
    if snapshot.baseline_run_id is None:
        return _not_applicable("baseline_integrity", "no_comparable_baseline")
    if snapshot.baseline_error is not None:
        return _error("baseline_integrity", snapshot.baseline_error)
    return CheckResult(
        "baseline_integrity",
        True,
        "passed",
        Decimal(1),
        Decimal(1),
        {"baseline_run_id": str(snapshot.baseline_run_id)},
    )


def _check_volume_drift(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    if snapshot.baseline_run_id is None:
        return _not_applicable(
            "volume_drift", "no_comparable_baseline", thresholds.max_volume_drift_pct
        )
    if snapshot.baseline_error is not None:
        return _error("volume_drift", snapshot.baseline_error)
    baseline_count = len(snapshot.baseline_member_ids or ())
    current_count = len(snapshot.member_ids)
    if baseline_count == 0:
        drift = Decimal(0) if current_count == 0 else Decimal(100)
    else:
        drift = Decimal(abs(current_count - baseline_count)) * 100 / Decimal(baseline_count)
    return CheckResult(
        "volume_drift",
        True,
        "failed" if drift > thresholds.max_volume_drift_pct else "passed",
        drift,
        thresholds.max_volume_drift_pct,
        {"current_members": current_count, "baseline_members": baseline_count},
    )


def _check_promotion_quality(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    explicit = [
        product
        for product in snapshot.products
        if product.promo_state == "shown" or product.promo_label
    ]
    parsed = sum(product.was_price is not None for product in explicit)
    parsed_pct = _percent(parsed, len(explicit))
    unknown = sum(product.promo_state in (None, "unknown") for product in snapshot.products)
    unknown_pct = _percent(unknown, len(snapshot.products)) or Decimal(0)
    parsed_below = parsed_pct is not None and parsed_pct < thresholds.min_promo_price_parse_pct
    unknown_above = unknown_pct > thresholds.max_promo_unknown_pct
    return CheckResult(
        "promotion_quality",
        False,
        "warning" if parsed_below or unknown_above else "passed",
        parsed_pct,
        thresholds.min_promo_price_parse_pct,
        {
            "explicit_promotion_markers": len(explicit),
            "was_price_parsed": parsed,
            "promo_unknown_pct": _decimal_text(unknown_pct),
            "promo_unknown_threshold_pct": _decimal_text(thresholds.max_promo_unknown_pct),
        },
    )


def _check_change_sanity(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    if snapshot.baseline_run_id is None:
        return _not_applicable(
            "change_sanity",
            "no_comparable_baseline",
            thresholds.max_price_change_warning_pct,
        )
    if snapshot.baseline_error is not None:
        return CheckResult(
            "change_sanity",
            False,
            "warning",
            None,
            thresholds.max_price_change_warning_pct,
            {"reason": snapshot.baseline_error},
        )
    if any(not category.discovery_complete for category in snapshot.categories):
        return _not_applicable("change_sanity", "discovery_incomplete")

    baseline = snapshot.baseline_products or {}
    current = {product.product_id: product for product in snapshot.products}
    comparable = [
        (current[product_id], baseline[product_id])
        for product_id in current.keys() & baseline.keys()
        if current[product_id].price is not None and baseline[product_id].price is not None
    ]
    changed_prices = sum(
        current_product.price != baseline_product.price
        for current_product, baseline_product in comparable
    )
    changed_pct = _percent(changed_prices, len(comparable)) or Decimal(0)
    baseline_ids = snapshot.baseline_member_ids or frozenset()
    gone_pct = _percent(len(baseline_ids - snapshot.member_ids), len(baseline_ids)) or Decimal(0)
    warning = (
        changed_pct > thresholds.max_price_change_warning_pct
        or gone_pct > thresholds.max_gone_warning_pct
    )
    return CheckResult(
        "change_sanity",
        False,
        "warning" if warning else "passed",
        changed_pct,
        thresholds.max_price_change_warning_pct,
        {
            "comparable_price_count": len(comparable),
            "price_changed_pct": _decimal_text(changed_pct),
            "gone_pct": _decimal_text(gone_pct),
            "gone_threshold_pct": _decimal_text(thresholds.max_gone_warning_pct),
        },
    )


def _check_scraper_health(
    snapshot: RuleSnapshot,
    thresholds: RuleThresholds,
) -> CheckResult:
    denominator = len(snapshot.products)
    refused = sum(product.outcome == Outcome.refused.value for product in snapshot.products)
    refusal_pct = _percent(refused, denominator) or Decimal(0)
    source_fields = [
        source
        for product in snapshot.products
        for field, source in product.field_sources.items()
        if field in {"name", "brand", "price", "category_path", "image_url"}
    ]
    fallbacks = sum(source != "jsonld" for source in source_fields)
    fallback_pct = _percent(fallbacks, len(source_fields)) or Decimal(0)
    warning = (
        refusal_pct > thresholds.max_refusal_warning_pct
        or fallback_pct > thresholds.max_fallback_warning_pct
    )
    return CheckResult(
        "scraper_health",
        False,
        "warning" if warning else "passed",
        refusal_pct,
        thresholds.max_refusal_warning_pct,
        {
            "refused_products": refused,
            "refusal_pct": _decimal_text(refusal_pct),
            "fallback_fields": fallbacks,
            "sourced_fields": len(source_fields),
            "fallback_pct": _decimal_text(fallback_pct),
            "fallback_threshold_pct": _decimal_text(thresholds.max_fallback_warning_pct),
        },
    )


def _check_canary_integrity(
    snapshot: RuleSnapshot,
    _thresholds: RuleThresholds,
) -> CheckResult:
    if snapshot.kind != "canary":
        return _not_applicable("canary_integrity", "not_a_canary_run")
    valid = bool(snapshot.products) and all(
        product.outcome == Outcome.ok.value and product.content_hash is not None
        for product in snapshot.products
    )
    valid_count = sum(
        product.outcome == Outcome.ok.value and product.content_hash is not None
        for product in snapshot.products
    )
    return CheckResult(
        "canary_integrity",
        True,
        "passed" if valid else "failed",
        _percent(valid_count, len(snapshot.products)) or Decimal(0),
        Decimal(100),
        {"products": len(snapshot.products), "valid": valid},
    )


def _field_fill_rate(products: Sequence[ProductFacts], field: str) -> Decimal:
    if field == "brand":
        return _percent(
            sum(bool(product.brand and product.brand.strip()) for product in products),
            len(products),
        ) or Decimal(0)
    elif field == "image_url":
        return _percent(
            sum(bool(product.image_url and product.image_url.strip()) for product in products),
            len(products),
        ) or Decimal(0)
    elif field == "category_path":
        return _percent(
            sum(bool(product.category_path) for product in products),
            len(products),
        ) or Decimal(0)
    raise ValueError(f"unsupported fill-rate field: {field}")


def _percent(numerator: int, denominator: int) -> Decimal | None:
    if denominator == 0:
        return None
    return (Decimal(numerator) * 100 / Decimal(denominator)).quantize(Decimal("0.01"))


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _allowed_url(url: str | None, hosts: set[str]) -> bool:
    if url is None:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname is not None
        and parts.hostname.casefold() in hosts
        and parts.username is None
        and parts.password is None
        and not parts.fragment
    )


def _mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return value
    return {}


def _not_applicable(
    name: str,
    reason: str,
    threshold: Decimal | None = None,
) -> CheckResult:
    return CheckResult(
        name,
        True,
        "passed",
        None,
        threshold,
        {"applicability": "not_applicable", "reason": reason},
    )


def _error(name: str, reason: str) -> CheckResult:
    return CheckResult(
        name,
        True,
        "error",
        None,
        None,
        {"reason": reason},
    )
