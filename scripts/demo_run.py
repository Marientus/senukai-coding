"""Create a frozen synthetic run without making network requests."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from bqscraper.coordinator import CategorySeed, Coordinator, RunSpec
from bqscraper.fetch import FetchResult, FixtureFetcher
from bqscraper.health.rules import GateResult, run_gate
from bqscraper.models import Outcome
from bqscraper.worker import CrawlWorker

_ORIGIN = "https://www.diy.com"
_CATEGORY_URL = f"{_ORIGIN}/category/demo-widgets.cat"
_PRODUCT_URL = f"{_ORIGIN}/departments/synthetic-demo-cordless-drill/990000001_BQ.prd"
_RETAILER_NAME = "Synthetic offline demo"


def create_demo_run(connection: psycopg.Connection[Any], *, archive_root: Path) -> GateResult:
    with connection.transaction():
        connection.execute(
            """
            INSERT INTO retailer (code, name, base_url)
            VALUES ('bq-demo', %s, %s)
            ON CONFLICT (code) DO NOTHING
            """,
            (_RETAILER_NAME, _ORIGIN),
        )
        retailer = connection.execute(
            "SELECT id, name, base_url FROM retailer WHERE code = 'bq-demo'"
        ).fetchone()
        if retailer is None or retailer[1:] != (_RETAILER_NAME, _ORIGIN):
            raise RuntimeError("bq-demo retailer is missing or is not the synthetic demo retailer")

    product = {
        "@context": "https://schema.org",
        "@type": "Product",
        "url": _PRODUCT_URL,
        "name": "Synthetic demo cordless drill",
        "brand": {"@type": "Brand", "name": "Demo Tools"},
        "image": [f"{_ORIGIN}/synthetic-demo-image.jpg"],
        "category": "Tools",
        "offers": {
            "@type": "Offer",
            "price": "12.50",
            "priceCurrency": "GBP",
            "availability": "https://schema.org/InStock",
            "seller": {"@type": "Organization", "name": "B&Q"},
        },
    }
    pages = {
        _CATEGORY_URL: (
            f'<a href="{_PRODUCT_URL}">Synthetic demo drill</a><p>Showing 1 of 1 products</p>'
        ).encode(),
        _PRODUCT_URL: (
            '<script type="application/ld+json">' + json.dumps(product) + "</script>"
        ).encode(),
    }
    spec = RunSpec(
        retailer_id=retailer[0],
        run_date=datetime.now(UTC).date(),
        kind="manual",
        categories=(CategorySeed(_CATEGORY_URL, "Synthetic demo tools"),),
        scope={"country": "UK", "source": "synthetic-offline-demo"},
        context_key="synthetic-offline-demo",
        parser_version="demo-v1",
        robots_hash=hashlib.sha256(b"synthetic offline fixture policy").hexdigest(),
    )
    with Coordinator(connection, retailer[0]) as coordinator:
        run = coordinator.create_or_resume(spec)
        worker = CrawlWorker(
            connection,
            run_id=run.run_id,
            fetcher=FixtureFetcher(
                {
                    url: FetchResult(url, url, 200, {"Content-Type": "text/html"}, body)
                    for url, body in pages.items()
                }
            ),
            archive_root=archive_root,
            robots_allowed=lambda _url: True,
        )
        while (result := worker.process_one()) is not None:
            if result.outcome is not Outcome.ok:
                raise RuntimeError(f"synthetic task {result.task_id} failed: {result.outcome}")
        coordinator.collect(run.run_id)
    return run_gate(connection, run.run_id)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--archive-root", type=Path, default=Path("data/raw/demo"))
    args = parser.parse_args()
    if not args.database_url:
        parser.error("set DATABASE_URL or pass --database-url")
    with psycopg.connect(args.database_url) as connection:
        result = create_demo_run(connection, archive_root=args.archive_root)
    print(
        json.dumps({"run_id": str(result.run_id), "gate_status": result.status, "synthetic": True})
    )
    return 0 if result.status == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
