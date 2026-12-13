"""Deterministic health checks. A run is published only if no blocking check fails."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from bqscraper.parse.product import PRICE_DISPLAY_MISMATCH
from bqscraper.values import is_valid_gtin

Row = Mapping[str, Any]

# Blocking thresholds (percentages).
MIN_COMPLETE_PCT = 99
MIN_FILL_PCT = {"image_url": 90, "category_path": 50}
MAX_FILL_DRIFT_PP = 10
MAX_INVALID_TYPE_PCT = 1
MAX_PRICE_DISPLAY_MISMATCH_PCT = 1
DISCOVERY_RANGE_PCT = (98, 102)
MIN_OBSERVED_PCT = 97
MAX_VOLUME_DRIFT_PCT = 20
# Warning thresholds.
MAX_IMPLAUSIBLE_PCT = 1
MAX_PRICE_CHANGED_PCT = 30
MAX_GONE_PCT = 10
MAX_PRICE = 50_000
MAX_DISCOUNT_PCT = 90

DRIFT_FIELDS = ("name", "brand", "ean", "price", "was_price", "image_url", "category_path")
MAX_SOURCE_DRIFT_PP = 5
_HTML = re.compile(r"<[^>]*>|&(?:#[0-9]+|#x[0-9a-f]+|[a-z][a-z0-9]+);", re.I)


@dataclass(frozen=True)
class Check:
    name: str
    blocking: bool
    status: str  # passed | failed | warning | skipped
    metric: float | None = None
    threshold: float | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunData:
    observations: Sequence[Row]  # every discovered product, whatever its outcome
    categories: Sequence[Row]
    baseline: Sequence[Row] | None = None  # 'ok' observations of the previous published run

    @property
    def ok(self) -> list[Row]:
        return [row for row in self.observations if row["outcome"] == "ok"]


def evaluate(data: RunData) -> list[Check]:
    checks: list[Callable[[RunData], Check]] = [
        completeness,
        field_fill,
        fill_drift,
        type_format,
        price_display,
        offer_uniqueness,
        discovery,
        observation_coverage,
        volume_drift,
        plausibility,
        change_sanity,
        source_consistency,
        source_drift,
    ]
    return [check(data) for check in checks]


def passed(checks: Sequence[Check]) -> bool:
    return not any(check.blocking and check.status == "failed" for check in checks)


def _pct(part: int, whole: int) -> float:
    return round(100 * part / whole, 2) if whole else 0.0


def _ids(rows: Sequence[Row]) -> list[str]:
    return sorted(str(row["retailer_product_id"]) for row in rows)[:20]


def _on_host(url: str | None, hosts: set[str]) -> bool:
    if not url:
        return False
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname in hosts


def completeness(data: RunData) -> Check:
    """Every discovered product has a name, a price in GBP and a seller, or is sold out."""

    def complete(row: Row) -> bool:
        sold_out = (
            row["is_available"] is False
            and bool(row["offers"])
            and all(o.get("availability") == "out_of_stock" for o in row["offers"])
        )
        has_price = (
            row["price"] is not None
            and row["price"] > 0
            and row["currency"] == "GBP"
            and row["seller_type"] in ("first_party", "marketplace")
        )
        return (
            bool(row["name"] and row["name"].strip())
            and _on_host(row["product_url"], {"www.diy.com"})
            and row["is_available"] is not None
            and (sold_out or has_price)
        )

    total = len(data.observations)
    incomplete = [row for row in data.observations if row["outcome"] != "ok" or not complete(row)]
    metric = _pct(total - len(incomplete), total)
    status = "passed" if total and metric >= MIN_COMPLETE_PCT else "failed"
    return Check(
        "completeness", True, status, metric, MIN_COMPLETE_PCT, {"incomplete": _ids(incomplete)}
    )


def _filled(row: Row, name: str) -> bool:
    value = row[name]
    return value is not None and value != [] and value != ""


def field_fill(data: RunData) -> Check:
    rows = data.ok
    rates = {name: _pct(sum(_filled(r, name) for r in rows), len(rows)) for name in MIN_FILL_PCT}
    low = {name: rate for name, rate in rates.items() if rate < MIN_FILL_PCT[name]}
    return Check(
        "field_fill", True, "failed" if low or not rows else "passed", details={"fill_pct": rates}
    )


def fill_drift(data: RunData) -> Check:
    """A field that suddenly empties out usually means the page layout changed."""
    if data.baseline is None:
        return Check("fill_drift", True, "skipped", details={"reason": "no baseline"})
    rows, base = data.ok, data.baseline
    drift = {
        name: round(
            _pct(sum(_filled(r, name) for r in rows), len(rows))
            - _pct(sum(_filled(r, name) for r in base), len(base)),
            2,
        )
        for name in DRIFT_FIELDS
    }
    worst = max((abs(value) for value in drift.values()), default=0.0)
    status = "failed" if worst > MAX_FILL_DRIFT_PP else "passed"
    return Check("fill_drift", True, status, worst, MAX_FILL_DRIFT_PP, {"drift_pp": drift})


def type_format(data: RunData) -> Check:
    def invalid(row: Row) -> bool:
        return (
            (row["currency"] is not None and row["currency"] != "GBP")
            or (row["ean"] is not None and not is_valid_gtin(row["ean"]))
            or not _on_host(row["product_url"], {"www.diy.com"})
            or (
                row["image_url"] is not None
                and not _on_host(row["image_url"], {"www.diy.com", "media.diy.com"})
            )
        )

    rows = data.ok
    bad = [row for row in rows if invalid(row)]
    metric = _pct(len(bad), len(rows))
    status = "failed" if metric > MAX_INVALID_TYPE_PCT else "passed"
    return Check("type_format", True, status, metric, MAX_INVALID_TYPE_PCT, {"invalid": _ids(bad)})


def _has_issue(row: Row, code: str) -> bool:
    return any(issue.get("code") == code for issue in row["issues"] or [])


def price_display(data: RunData) -> Check:
    """The parsed price must match the price printed on the page."""
    rows = data.ok
    bad = [row for row in rows if _has_issue(row, PRICE_DISPLAY_MISMATCH)]
    metric = _pct(len(bad), len(rows))
    status = "failed" if metric > MAX_PRICE_DISPLAY_MISMATCH_PCT else "passed"
    return Check(
        "price_display",
        True,
        status,
        metric,
        MAX_PRICE_DISPLAY_MISMATCH_PCT,
        {"mismatched": _ids(bad)},
    )


def offer_uniqueness(data: RunData) -> Check:
    bad = [
        row
        for row in data.ok
        if any(n > 1 for n in Counter(o.get("offer_key") for o in row["offers"] or []).values())
    ]
    status = "failed" if bad else "passed"
    return Check("offer_uniqueness", True, status, len(bad), 0, {"duplicated": _ids(bad)})


def discovery(data: RunData) -> Check:
    """Every category was paged to the end and found about as many products as it advertises."""
    problems = {}
    for category in data.categories:
        advertised, found = category["advertised_total"], category["discovered"]
        ratio = _pct(found, advertised) if advertised else None
        if not category["complete"]:
            problems[category["name"]] = f"stopped: {category['stop_reason']}"
        elif ratio is None or not DISCOVERY_RANGE_PCT[0] <= ratio <= DISCOVERY_RANGE_PCT[1]:
            problems[category["name"]] = f"found {found} of {advertised} advertised"
    advertised = sum(c["advertised_total"] or 0 for c in data.categories)
    metric = _pct(sum(c["discovered"] for c in data.categories), advertised)
    status = "failed" if problems or not data.categories else "passed"
    return Check("discovery", True, status, metric, DISCOVERY_RANGE_PCT[0], {"problems": problems})


def observation_coverage(data: RunData) -> Check:
    outcomes = Counter(str(row["outcome"]) for row in data.observations)
    metric = _pct(outcomes["ok"], len(data.observations))
    status = "passed" if metric >= MIN_OBSERVED_PCT else "failed"
    return Check(
        "observation_coverage",
        True,
        status,
        metric,
        MIN_OBSERVED_PCT,
        {"outcomes": dict(outcomes)},
    )


def volume_drift(data: RunData) -> Check:
    if not data.baseline:
        return Check("volume_drift", True, "skipped", details={"reason": "no baseline"})
    metric = round(abs(_pct(len(data.ok), len(data.baseline)) - 100), 2)
    status = "failed" if metric > MAX_VOLUME_DRIFT_PCT else "passed"
    return Check(
        "volume_drift",
        True,
        status,
        metric,
        MAX_VOLUME_DRIFT_PCT,
        {"products": len(data.ok), "baseline_products": len(data.baseline)},
    )


def plausibility(data: RunData) -> Check:
    reasons: Counter[str] = Counter()
    flagged: list[Row] = []
    for row in data.ok:
        price, was = row["price"], row["was_price"]
        found = []
        if price is not None and not 0 < price < MAX_PRICE:
            found.append("price_out_of_range")
        if price is not None and was is not None:
            if was <= price:
                found.append("was_price_not_above_price")
            elif (was - price) * 100 / was > MAX_DISCOUNT_PCT:
                found.append("discount_above_maximum")
        if row["name"] and (len(row["name"]) > 300 or _HTML.search(row["name"])):
            found.append("invalid_name")
        if found:
            reasons.update(found)
            flagged.append(row)
    metric = _pct(len(flagged), len(data.ok))
    status = "warning" if metric > MAX_IMPLAUSIBLE_PCT else "passed"
    return Check(
        "plausibility",
        False,
        status,
        metric,
        MAX_IMPLAUSIBLE_PCT,
        {"reasons": dict(reasons), "flagged": _ids(flagged)},
    )


def change_sanity(data: RunData) -> Check:
    """Warn when an unusual share of prices changed or products vanished since the last run."""
    if data.baseline is None:
        return Check("change_sanity", False, "skipped", details={"reason": "no baseline"})
    base = {row["product_id"]: row for row in data.baseline}
    current = {row["product_id"]: row for row in data.ok}
    comparable = [
        pid
        for pid in current.keys() & base.keys()
        if current[pid]["price"] is not None and base[pid]["price"] is not None
    ]
    changed = sum(current[pid]["price"] != base[pid]["price"] for pid in comparable)
    seen = {row["product_id"] for row in data.observations}
    changed_pct = _pct(changed, len(comparable))
    gone_pct = _pct(len(base.keys() - seen), len(base))
    warning = changed_pct > MAX_PRICE_CHANGED_PCT or gone_pct > MAX_GONE_PCT
    return Check(
        "change_sanity",
        False,
        "warning" if warning else "passed",
        changed_pct,
        MAX_PRICE_CHANGED_PCT,
        {"price_changed_pct": changed_pct, "gone_pct": gone_pct},
    )


def source_consistency(data: RunData) -> Check:
    """JSON-LD, hydration state and visible HTML should agree on the same field."""
    fields: Counter[str] = Counter()
    flagged = []
    for row in data.ok:
        mismatched = {i["field"] for i in row["issues"] or [] if i.get("code") == "source_mismatch"}
        if mismatched:
            fields.update(mismatched)
            flagged.append(row)
    return Check(
        "source_consistency",
        False,
        "warning" if flagged else "passed",
        len(flagged),
        None,
        {"fields": dict(fields), "flagged": _ids(flagged)},
    )


def source_drift(data: RunData) -> Check:
    """Warn when values move between sources, e.g. JSON-LD thins out and CSS fallback takes over.

    The fill rate can stay flat while the page quietly loses its structured data.
    """
    if data.baseline is None:
        return Check("source_drift", False, "skipped", details={"reason": "no baseline"})

    def shares(rows: Sequence[Row], name: str) -> dict[str, float]:
        counts = Counter(str((row["field_sources"] or {}).get(name)) for row in rows)
        return {source: _pct(n, len(rows)) for source, n in counts.items()}

    drift: dict[str, dict[str, float]] = {}
    for name in DRIFT_FIELDS:
        now, before = shares(data.ok, name), shares(data.baseline, name)
        moved = {s: round(now.get(s, 0) - before.get(s, 0), 2) for s in now.keys() | before.keys()}
        drift[name] = {source: pp for source, pp in moved.items() if pp}
    worst = max((abs(pp) for moved in drift.values() for pp in moved.values()), default=0.0)
    status = "warning" if worst > MAX_SOURCE_DRIFT_PP else "passed"
    return Check("source_drift", False, status, worst, MAX_SOURCE_DRIFT_PP, {"source_pp": drift})


# --- database side ---------------------------------------------------------------------------

OBSERVATIONS_SQL = """
    SELECT p.retailer_product_id, o.*
    FROM observation AS o JOIN product AS p ON p.id = o.product_id
    WHERE o.run_id = %s
    ORDER BY p.retailer_product_id
"""


def find_baseline(connection: Connection[Any], run_id: UUID) -> UUID | None:
    """The latest published run that crawled exactly the same categories."""
    row = connection.execute(
        """
        SELECT previous.id
        FROM scrape_run AS run
        JOIN scrape_run AS previous
          ON previous.retailer_id = run.retailer_id
         AND previous.scope = run.scope
         AND previous.status = 'published'
         AND previous.id <> run.id
        WHERE run.id = %s
        ORDER BY previous.published_at DESC
        LIMIT 1
        """,
        (run_id,),
    ).fetchone()
    return row[0] if row else None


def load_run(connection: Connection[Any], run_id: UUID) -> RunData:
    with connection.cursor(row_factory=dict_row) as cursor:
        observations = cursor.execute(OBSERVATIONS_SQL, (run_id,)).fetchall()
        categories = cursor.execute(
            "SELECT * FROM run_category WHERE run_id = %s ORDER BY url", (run_id,)
        ).fetchall()
        baseline = None
        baseline_id = find_baseline(connection, run_id)
        if baseline_id is not None:
            rows = cursor.execute(OBSERVATIONS_SQL, (baseline_id,)).fetchall()
            baseline = [row for row in rows if row["outcome"] == "ok"]
    return RunData(observations, categories, baseline)


def run_gate(connection: Connection[Any], run_id: UUID) -> list[Check]:
    """Evaluate a collected run, store the results and reject it if a blocking check fails."""
    status = connection.execute("SELECT status FROM scrape_run WHERE id = %s", (run_id,)).fetchone()
    if status is None or status[0] not in ("collected", "rejected"):
        raise ValueError(f"run {run_id} is not collected")
    checks = evaluate(load_run(connection, run_id))
    with connection.transaction():
        connection.execute(
            "DELETE FROM health_check WHERE run_id = %s AND layer = 'rule'", (run_id,)
        )
        for check in checks:
            connection.execute(
                """
                INSERT INTO health_check
                    (run_id, layer, name, blocking, status, metric, threshold, details)
                VALUES (%s, 'rule', %s, %s, %s, %s, %s, %s)
                """,
                (
                    run_id,
                    check.name,
                    check.blocking,
                    check.status,
                    check.metric,
                    check.threshold,
                    Jsonb(check.details, dumps=_dumps),
                ),
            )
        connection.execute(
            "UPDATE scrape_run SET status = %s WHERE id = %s",
            ("collected" if passed(checks) else "rejected", run_id),
        )
    return checks


def _dumps(value: object) -> str:
    return json.dumps(value, default=str)
