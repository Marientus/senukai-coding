"""Published-run report and portable data exports."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus


class RunExportError(RuntimeError):
    """A published run cannot be safely exported."""


@dataclass(frozen=True)
class ExportPaths:
    directory: Path
    report: Path
    products: Path
    health: Path


_PRODUCT_FIELDS = (
    "name",
    "description",
    "brand",
    "ean",
    "price",
    "currency",
    "was_price",
    "promo_state",
    "promo_label",
    "category_path",
    "seller_name",
    "seller_type",
    "offers",
    "is_available",
    "product_url",
    "image_url",
    "attributes",
    "field_sources",
    "content_hash",
)


def export_published_run(
    connection: Connection[Any],
    run_id: UUID,
    output_root: Path,
) -> ExportPaths:
    """Write a consistent report, health document, and product JSONL for one published run."""
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise RunExportError("export requires an idle connection")
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        run = connection.execute(
            """
            SELECT run.retailer_id, retailer.name, run.run_date, run.kind, run.status,
                   run.started_at, run.collected_at, run.decided_at, run.published_at,
                   run.baseline_run_id, run.gate_check_execution_id, run.stats
            FROM scrape_run AS run
            JOIN retailer ON retailer.id = run.retailer_id
            WHERE run.id = %s
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            raise RunExportError(f"run {run_id} does not exist")
        if run[4] != "published":
            raise RunExportError(f"run {run_id} is not published")

        categories = _load_coverage(connection, run_id)
        gate = _load_gate(connection, run[10])
        llm = _load_llm_audit(connection, run_id)
        products = _load_products(connection, run_id)

    if llm["status"] == "complete":
        suggestions = {
            entry["details"]["product_id"]: entry["details"]["title_suggestions"]
            for entry in llm["findings"]
            if entry["name"].startswith("product:") and "title_suggestions" in entry["details"]
        }
        for row in products:
            product_id = str(row["product_id"])
            if row["product"] is not None and product_id in suggestions:
                row["llm_title_suggestions"] = suggestions[product_id]

    health = _build_health(run_id, run, categories, gate, llm)
    directory = Path(output_root) / str(run_id)
    paths = ExportPaths(
        directory=directory,
        report=directory / "report.md",
        products=directory / "products.jsonl",
        health=directory / "health.json",
    )
    product_text = "".join(f"{_json_text(product)}\n" for product in products)
    _write_atomic(paths.products, product_text)
    _write_atomic(paths.health, json.dumps(health, indent=2, sort_keys=True, default=_json_default))
    _write_atomic(paths.report, _render_report(health))
    return paths


def _load_coverage(connection: Connection[Any], run_id: UUID) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT category.name, coverage.advertised_total, coverage.discovered,
               coverage.fetched, coverage.parsed, coverage.valid, coverage.persisted,
               coverage.fetch_failed, coverage.parse_failed, coverage.rejected,
               coverage.pages, coverage.discovery_complete, coverage.stop_reason
        FROM run_category_coverage AS coverage
        JOIN category ON category.id = coverage.category_id
        WHERE coverage.run_id = %s
        ORDER BY category.name, category.id
        """,
        (run_id,),
    ).fetchall()
    fields = (
        "name",
        "advertised_total",
        "discovered",
        "fetched",
        "parsed",
        "valid",
        "persisted",
        "fetch_failed",
        "parse_failed",
        "rejected",
        "pages",
        "discovery_complete",
        "stop_reason",
    )
    return [dict(zip(fields, row, strict=True)) for row in rows]


def _load_gate(connection: Connection[Any], execution_id: UUID | None) -> dict[str, Any]:
    if execution_id is None:
        return {"execution_id": None, "status": "not_run", "required_checks": [], "checks": []}
    execution = connection.execute(
        """
        SELECT status, required_checks
        FROM check_execution
        WHERE id = %s AND kind = 'gate'
        """,
        (execution_id,),
    ).fetchone()
    if execution is None:
        raise RunExportError("published run has no gate execution")
    rows = connection.execute(
        """
        SELECT check_name, blocking, status, metric, threshold, details
        FROM check_result
        WHERE execution_id = %s AND layer = 'rule'
        ORDER BY check_name
        """,
        (execution_id,),
    ).fetchall()
    checks = [
        {
            "name": row[0],
            "blocking": row[1],
            "status": row[2],
            "metric": row[3],
            "threshold": row[4],
            "details": row[5],
        }
        for row in rows
    ]
    return {
        "execution_id": execution_id,
        "status": execution[0],
        "required_checks": list(execution[1]),
        "checks": checks,
    }


def _load_llm_audit(connection: Connection[Any], run_id: UUID) -> dict[str, Any]:
    audit = connection.execute(
        """
        SELECT execution.id, execution.status, audit.status, audit.model,
               audit.prompt_version, audit.items, audit.batches, audit.refusals,
               audit.input_tokens, audit.output_tokens, audit.request_ids, audit.reason
        FROM check_execution AS execution
        JOIN llm_audit AS audit ON audit.execution_id = execution.id
        WHERE execution.run_id = %s
        ORDER BY execution.started_at DESC, execution.id DESC
        LIMIT 1
        """,
        (run_id,),
    ).fetchone()
    if audit is None:
        return {
            "status": "not_audited",
            "display_status": "NOT AUDITED",
            "reason": "no_audit_record",
            "findings": [],
        }
    findings = connection.execute(
        """
        SELECT check_name, status, metric, details
        FROM check_result
        WHERE execution_id = %s AND layer = 'llm'
          AND check_name <> 'sample_manifest'
        ORDER BY check_name
        """,
        (audit[0],),
    ).fetchall()
    status = audit[2]
    return {
        "execution_id": audit[0],
        "execution_status": audit[1],
        "status": status,
        "display_status": "AUDITED" if status == "complete" else "NOT AUDITED",
        "model": audit[3],
        "prompt_version": audit[4],
        "items": audit[5],
        "batches": audit[6],
        "refusals": audit[7],
        "input_tokens": audit[8],
        "output_tokens": audit[9],
        "request_ids": list(audit[10]),
        "reason": audit[11],
        "findings": [
            {"name": row[0], "status": row[1], "confidence": row[2], "details": row[3]}
            for row in findings
        ],
    }


def _load_products(connection: Connection[Any], run_id: UUID) -> list[dict[str, object]]:
    rows = connection.execute(
        f"""
        SELECT product.id, product.retailer_product_id, ledger.outcome, ledger.checked_at,
               ledger.attempts, ledger.http_status, ledger.error, ledger.version_run_id,
               {", ".join(f"version.{field}" for field in _PRODUCT_FIELDS)},
               quarantine.reasons
        FROM run_product AS ledger
        JOIN product ON product.retailer_id = ledger.retailer_id
                    AND product.id = ledger.product_id
        LEFT JOIN product_version AS version
          ON version.run_date = ledger.version_run_date
         AND version.run_id = ledger.version_run_id
         AND version.product_id = ledger.product_id
        LEFT JOIN quarantined_product AS quarantine
          ON quarantine.run_id = ledger.run_id
         AND quarantine.product_id = ledger.product_id
        WHERE ledger.run_id = %s
        ORDER BY product.retailer_product_id, product.id
        """,
        (run_id,),
    ).fetchall()
    memberships = _load_memberships(connection, run_id)
    result: list[dict[str, object]] = []
    for row in rows:
        version_values = row[8:-1]
        product = (
            dict(zip(_PRODUCT_FIELDS, version_values, strict=True)) if row[7] is not None else None
        )
        result.append(
            {
                "product_id": row[0],
                "retailer_product_id": row[1],
                "outcome": row[2],
                "checked_at": row[3],
                "attempts": row[4],
                "http_status": row[5],
                "error": row[6],
                "version_run_id": row[7],
                "membership_categories": memberships.get(row[0], []),
                "product": product,
                "quarantined": row[-1] is not None,
                "quarantine_reasons": row[-1] or [],
            }
        )
    return result


def _load_memberships(
    connection: Connection[Any],
    run_id: UUID,
) -> dict[UUID, list[str]]:
    rows = connection.execute(
        """
        SELECT membership.product_id, array_agg(DISTINCT category.name ORDER BY category.name)
        FROM run_product_membership AS membership
        JOIN category ON category.id = membership.category_id
        WHERE membership.run_id = %s
        GROUP BY membership.product_id
        ORDER BY membership.product_id
        """,
        (run_id,),
    ).fetchall()
    return {row[0]: list(row[1]) for row in rows}


def _build_health(
    run_id: UUID,
    run: Sequence[Any],
    categories: list[dict[str, Any]],
    gate: dict[str, Any],
    llm: dict[str, Any],
) -> dict[str, Any]:
    counts = {
        key: sum(int(category[key] or 0) for category in categories)
        for key in (
            "discovered",
            "fetched",
            "parsed",
            "valid",
            "persisted",
            "fetch_failed",
            "parse_failed",
            "rejected",
            "pages",
        )
    }
    return {
        "run": {
            "id": run_id,
            "retailer": run[1],
            "date": run[2],
            "kind": run[3],
            "status": run[4],
            "started_at": run[5],
            "collected_at": run[6],
            "decided_at": run[7],
            "published_at": run[8],
            "baseline_run_id": run[9],
            "stats": run[11],
        },
        "crawl": {
            **counts,
            "category_count": len(categories),
            "discovery_complete": bool(categories)
            and all(bool(category["discovery_complete"]) for category in categories),
            "categories": categories,
        },
        "gate": gate,
        "llm": llm,
    }


def _render_report(health: Mapping[str, Any]) -> str:
    run = health["run"]
    crawl = health["crawl"]
    gate = health["gate"]
    llm = health["llm"]
    if not all(isinstance(value, Mapping) for value in (run, crawl, gate, llm)):
        raise TypeError("run report sections must be mappings")
    category_rows = crawl["categories"]
    check_rows = gate["checks"]
    if not isinstance(category_rows, Sequence) or not isinstance(check_rows, Sequence):
        raise TypeError("run report rows must be sequences")
    lines = [
        f"# Run report - {_markdown(run['date'])}",
        "",
        f"- Run ID: `{_markdown(run['id'])}`",
        f"- Retailer: {_markdown(run['retailer'])}",
        f"- Status: **{_markdown(run['status'])}**",
        f"- Kind: {_markdown(run['kind'])}",
        "",
        "## Crawl",
        "",
        f"- Categories: {crawl['category_count']}",
        f"- Products discovered / fetched / parsed / persisted: "
        f"{crawl['discovered']} / {crawl['fetched']} / {crawl['parsed']} / "
        f"{crawl['persisted']} (observations, before quarantine)",
        f"- Listing pagination terminal reached: {crawl['discovery_complete']}",
        "",
        "| Category | Advertised | Discovered | Reconciled | Fetched | Parsed | Valid | "
        "Persisted | "
        "Pagination terminal | Stop reason |",
        "|---|---:|---:|---:|---:|---:|---:|---:|:---:|---|",
    ]
    for category in category_rows:
        if isinstance(category, Mapping):
            advertised = category.get("advertised_total")
            discovered = category.get("discovered")
            if isinstance(advertised, int) and advertised > 0 and isinstance(discovered, int):
                reconciled = f"{Decimal(discovered) * 100 / Decimal(advertised):.2f}%"
            else:
                reconciled = "n/a"
            lines.append(
                "| "
                + " | ".join(
                    _markdown(value)
                    for value in (
                        category.get("name"),
                        advertised if advertised is not None else "n/a",
                        discovered,
                        reconciled,
                        category.get("fetched"),
                        category.get("parsed"),
                        category.get("valid"),
                        category.get("persisted"),
                        category.get("discovery_complete"),
                        category.get("stop_reason"),
                    )
                )
                + " |"
            )
    reconciliation = next(
        (
            check
            for check in check_rows
            if isinstance(check, Mapping) and check.get("name") == "discovery_reconciliation"
        ),
        None,
    )
    if isinstance(reconciliation, Mapping) and isinstance(reconciliation.get("details"), Mapping):
        details = reconciliation["details"]
        minimum, maximum = details.get("minimum_pct"), details.get("maximum_pct")
        if minimum is not None and maximum is not None:
            lines.extend(
                [
                    "",
                    f"- Advertised-total reconciliation range: {_markdown(minimum)}%–"
                    f"{_markdown(maximum)}%. Reaching the last page does not prove that every "
                    "advertised product was discovered.",
                ]
            )
    quality = next(
        (
            check
            for check in check_rows
            if isinstance(check, Mapping) and check.get("name") == "record_quality"
        ),
        None,
    )
    if isinstance(quality, Mapping) and isinstance(quality.get("details"), Mapping):
        details = quality["details"]
        lines.extend(
            [
                f"- Record quality: {_markdown(details.get('healthy_products'))}/"
                f"{_markdown(details.get('discovered_products'))} healthy "
                f"({_markdown(quality.get('metric'))}%), "
                f"{_markdown(details.get('quarantined_products'))} quarantined.",
            ]
        )
    completeness = next(
        (
            check
            for check in check_rows
            if isinstance(check, Mapping) and check.get("name") == "completeness"
        ),
        None,
    )
    if isinstance(completeness, Mapping) and isinstance(completeness.get("details"), Mapping):
        details = completeness["details"]
        lines.append(
            f"- Required-field completeness: {_markdown(details.get('complete_products'))}/"
            f"{_markdown(details.get('discovered_products'))} non-quarantined observations; "
            "quarantined products are excluded (see record quality)."
        )
    lines.extend(
        [
            "",
            "## Rule gate",
            "",
            f"- Rule gate: **{_markdown(gate['status'])}**",
            f"- Execution: `{_markdown(gate['execution_id'])}`",
            "",
            "| Check | Blocking | Status | Metric | Threshold |",
            "|---|:---:|---|---:|---:|",
        ]
    )
    for check in check_rows:
        if isinstance(check, Mapping):
            status = check.get("status")
            details = check.get("details")
            if (
                status == "passed"
                and isinstance(details, Mapping)
                and details.get("applicability") == "not_applicable"
            ):
                status = f"not applicable ({details.get('reason', 'no comparable baseline')})"
            lines.append(
                "| "
                + " | ".join(
                    _markdown(check[key]) if key != "status" else _markdown(status)
                    for key in ("name", "blocking", "status", "metric", "threshold")
                )
                + " |"
            )
    display_status = str(llm["display_status"])
    llm_line = display_status
    if llm.get("status") != "not_audited":
        llm_line += f" ({_markdown(llm['status'])})"
    if llm.get("reason"):
        llm_line += f" - {_markdown(llm['reason'])}"
    lines.extend(["", "## LLM audit", "", f"- Status: **{llm_line}**"])
    if llm.get("findings"):
        lines.extend(["", "| Finding | Status | Confidence |", "|---|---|---:|"])
        for finding in llm["findings"]:
            if isinstance(finding, Mapping):
                lines.append(
                    f"| {_markdown(finding['name'])} | {_markdown(finding['status'])} "
                    f"| {_markdown(finding['confidence'])} |"
                )
    lines.append("")
    return "\n".join(lines)


def _markdown(value: object) -> str:
    return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ")


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=_json_default)


def _json_default(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
