"""Command line: bqscraper <command> [options]. Every command prints one JSON line."""

from __future__ import annotations

import argparse
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from bqscraper import __version__
from bqscraper.db import connect, migrate

DEFAULT_CATEGORIES = [
    "https://www.diy.com/electrical-security/security-safety/security-cameras.cat",
    "https://www.diy.com/electrical-security/security-safety/security-camera-accessories.cat",
    "https://www.diy.com/electrical-security/security-safety/alarms.cat",
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="bqscraper", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--database-url", help="defaults to $DATABASE_URL")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("migrate", help="create or update the database schema")

    crawl = commands.add_parser("crawl", help="crawl categories, check health and publish")
    crawl.add_argument("--category", action="append", help="category URL (repeatable)")
    source = crawl.add_mutually_exclusive_group()
    source.add_argument("--fetcher", choices=("browser", "http"), default="browser")
    source.add_argument("--replay", type=Path, metavar="WARC", help="re-parse a saved WARC file")
    crawl.add_argument("--delay", type=float, default=1.0, help="seconds between requests")
    crawl.add_argument("--warc-dir", type=Path, default=Path("data/raw"))
    crawl.add_argument("--llm-model", help="also review saved pages and titles with this model")
    crawl.add_argument("--no-publish", action="store_true")

    commands.add_parser("health", help="re-run the rule checks").add_argument(
        "--run", type=UUID, required=True
    )
    publish = commands.add_parser("publish", help="publish a collected run that passes the gate")
    publish.add_argument("--run", type=UUID, required=True)
    publish.add_argument(
        "--accept",
        action="append",
        default=[],
        metavar="CHECK",
        help="publish despite this reviewed blocking check failing (repeatable; recorded)",
    )

    review = commands.add_parser(
        "llm-check",
        aliases=["extract-titles"],
        help="check saved pages and extract title attributes",
    )
    review.add_argument("--run", type=UUID, required=True)
    review.add_argument("--model", required=True)
    review.add_argument("--seed", type=int, default=0)

    repair = commands.add_parser("repair-parser", help="ask an LLM for a replacement selector")
    repair.add_argument("--run", type=UUID, required=True)
    repair.add_argument("--field", choices=("name", "price", "was_price"), required=True)
    repair.add_argument("--model", required=True)
    repair.add_argument(
        "--check-known", action="store_true", help="test on pages whose value is already known"
    )

    report = commands.add_parser("report", help="export a run to JSONL and Markdown")
    report.add_argument("--run", type=UUID, required=True)
    report.add_argument("--output", type=Path, default=Path("data/runs"))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        with connect(args.database_url) as connection:
            result = _run(connection, args)
    except (ValueError, RuntimeError) as exc:
        result = {"status": "error", "reason": str(exc)}
    print(json.dumps(result, default=str, sort_keys=True))
    return 1 if result.get("status") in ("error", "failed", "rejected", "refused") else 0


def _run(connection: Any, args: argparse.Namespace) -> dict[str, Any]:
    from bqscraper.health.rules import passed, run_gate
    from bqscraper.publish import publish

    if args.command == "migrate":
        migrate(connection)
        return {"status": "migrated"}
    if args.command == "crawl":
        return _crawl(connection, args)
    if args.command == "health":
        checks = run_gate(connection, args.run)
        failed = [c.name for c in checks if c.blocking and c.status == "failed"]
        return {"status": "passed" if passed(checks) else "rejected", "failed": failed}
    if args.command == "publish":
        return {"status": "published", "changes": publish(connection, args.run, args.accept)}
    if args.command in ("llm-check", "extract-titles"):
        from bqscraper.health.llm import review_products

        return review_products(connection, args.run, model=args.model, seed=args.seed)
    if args.command == "repair-parser":
        from bqscraper.parser_repair import propose_parser_repair

        repair = propose_parser_repair(
            connection, args.run, args.field, model=args.model, check_known=args.check_known
        )
        return {
            "status": repair.status,
            "selector": repair.selector,
            "note": repair.note,
            "samples": repair.samples,
        }
    from bqscraper.report import export_run

    return {"status": "exported", "path": str(export_run(connection, args.run, args.output))}


def _crawl(connection: Any, args: argparse.Namespace) -> dict[str, Any]:
    from bqscraper.crawl import crawl
    from bqscraper.fetch import BrowserFetcher, Fetcher, HttpFetcher, ReplayFetcher
    from bqscraper.health.rules import passed, run_gate
    from bqscraper.publish import publish

    fetcher: Fetcher
    if args.replay:
        fetcher = ReplayFetcher(args.replay)
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        warc = args.warc_dir / stamp / "pages.warc.gz"
        live = BrowserFetcher if args.fetcher == "browser" else HttpFetcher
        fetcher = live(warc, args.delay)
    try:
        run_id = crawl(connection, fetcher, args.category or DEFAULT_CATEGORIES)
    finally:
        fetcher.close()

    status = connection.execute("SELECT status, error FROM scrape_run WHERE id = %s", (run_id,))
    run_status, error = status.fetchone()
    result: dict[str, Any] = {"run_id": run_id, "status": run_status, "reason": error}
    if run_status != "collected":
        return result
    if args.llm_model:
        from bqscraper.health.llm import review_products

        result["llm_check"] = review_products(connection, run_id, model=args.llm_model)
    checks = run_gate(connection, run_id)
    result["failed_checks"] = [c.name for c in checks if c.blocking and c.status == "failed"]
    if not passed(checks):
        result["status"] = "rejected"
    elif not args.no_publish:
        result.update(status="published", changes=publish(connection, run_id))
    return result
