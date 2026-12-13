"""Export one run as products.jsonl, health.json and a short report.md."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row

PRODUCT_COLUMNS = (
    "retailer_product_id",
    "name",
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
    "is_available",
    "product_url",
    "image_url",
    "attributes",
    "offers",
    "categories",
    "checked_at",
)


def export_run(connection: Connection[Any], run_id: UUID, output: Path) -> Path:
    with connection.cursor(row_factory=dict_row) as cursor:
        run = cursor.execute("SELECT * FROM scrape_run WHERE id = %s", (run_id,)).fetchone()
        if run is None:
            raise ValueError(f"run {run_id} does not exist")
        products = cursor.execute(
            f"""
            SELECT {
                ", ".join(
                    f"p.{c}" if c == "retailer_product_id" else f"o.{c}" for c in PRODUCT_COLUMNS
                )
            },
                   c.change, c.changed_fields
            FROM observation AS o
            JOIN product AS p ON p.id = o.product_id
            LEFT JOIN product_change AS c ON c.run_id = o.run_id AND c.product_id = o.product_id
            WHERE o.run_id = %s AND o.outcome = 'ok'
            ORDER BY p.retailer_product_id
            """,
            (run_id,),
        ).fetchall()
        categories = cursor.execute(
            "SELECT * FROM run_category WHERE run_id = %s ORDER BY url", (run_id,)
        ).fetchall()
        checks = cursor.execute(
            "SELECT * FROM health_check WHERE run_id = %s ORDER BY layer DESC, name", (run_id,)
        ).fetchall()
        outcomes = {
            row["outcome"]: row["count"]
            for row in cursor.execute(
                "SELECT outcome, count(*) FROM observation WHERE run_id = %s GROUP BY 1",
                (run_id,),
            )
        }
        changes = Counter(
            row["change"]
            for row in cursor.execute(
                "SELECT change FROM product_change WHERE run_id = %s", (run_id,)
            )
        )

    target = output / str(run_id)
    target.mkdir(parents=True, exist_ok=True)
    with (target / "products.jsonl").open("w", encoding="utf-8") as handle:
        for product in products:
            handle.write(json.dumps(product, default=str, ensure_ascii=False) + "\n")
    (target / "health.json").write_text(
        json.dumps({"run": run, "categories": categories, "checks": checks}, default=str, indent=2),
        encoding="utf-8",
    )
    (target / "report.md").write_text(
        render_report(run, categories, checks, outcomes, changes), encoding="utf-8"
    )
    return target


def render_report(
    run: dict[str, Any],
    categories: list[dict[str, Any]],
    checks: list[dict[str, Any]],
    outcomes: dict[str, int],
    changes: Counter[str],
) -> str:
    lines = [
        f"# Run {run['id']}",
        "",
        f"- Status: **{run['status']}** (source: {run['source']}, parser: {run['parser_version']})",
        f"- Started {run['started_at']}, finished {run['finished_at']}",
        f"- Baseline run: {run['baseline_run_id'] or 'none (first run of this scope)'}",
        f"- Product outcomes: {', '.join(f'{k} {v}' for k, v in sorted(outcomes.items()))}",
        f"- Changes: {', '.join(f'{k} {v}' for k, v in sorted(changes.items())) or 'none'}",
        "",
        "## Discovery",
        "",
        "| Category | Pages | Discovered | Repeated tiles | Advertised | Complete |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    lines += [
        f"| {c['name']} | {c['pages']} | {c['discovered']} | {c['repeated']} | "
        f"{c['advertised_total']} | {'yes' if c['complete'] else c['stop_reason']} |"
        for c in categories
    ]
    lines += ["", "## Rule checks", "", "| Check | Blocking | Status | Metric | Threshold |"]
    lines += ["| --- | --- | --- | ---: | ---: |"]
    lines += [
        f"| {c['name']} | {'yes' if c['blocking'] else 'no'} | {c['status']}"
        f"{' (accepted at publish)' if c['details'].get('accepted') else ''} | "
        f"{_number(c['metric'])} | {_number(c['threshold'])} |"
        for c in checks
        if c["layer"] == "rule"
    ]
    llm = [c for c in checks if c["layer"] == "llm"]
    summary = next((c for c in llm if c["name"] == "title_extraction"), None)
    if summary:
        details = summary["details"]
        lines += [
            "",
            "## LLM review (advisory)",
            "",
            f"- {summary['status']}: {details.get('items')} products sampled "
            f"({details.get('flagged_items', 0)} flagged by the parser, the rest random) with "
            f"{details.get('model')} ({details.get('prompt_version')}), "
            f"{details.get('input_tokens')} input / {details.get('output_tokens')} output tokens, "
            f"{details.get('rejected_values')} title suggestions rejected, "
            f"{details.get('pack_conflicts', 0)} title/spec pack conflicts",
        ]
        if details.get("reason"):
            lines.append(f"- Reason: {details['reason']}")
        page_checks = details.get("page_checks")
        if page_checks is not None:
            counts = ", ".join(f"{page_checks[v]} {v}" for v in ("match", "mismatch", "unclear"))
            lines.append(
                f"- Saved-page comparison: {counts}. Values and quotes are in health.json."
            )
        for check in llm:
            if not check["name"].startswith("title:"):
                continue
            product_id = check["name"].removeprefix("title:")
            finding = check["details"].get("page_check", {})
            if finding.get("verdict") == "mismatch":
                lines.append(f"- {product_id}: suspected {finding['field']} mismatch")
            conflict = check["details"].get("pack_conflict")
            if conflict:
                lines.append(
                    f"- {product_id}: title says {conflict['title']!r}, "
                    f"spec table says pack quantity {conflict['spec']!r}"
                )
            attributes = check["details"].get("title_attributes")
            if attributes:
                pairs = ", ".join(f"{k}={v}" for k, v in attributes.items())
                lines.append(f"- {product_id}: {pairs}")
    return "\n".join(lines) + "\n"


def _number(value: Any) -> str:
    return "" if value is None else f"{float(value):g}"
