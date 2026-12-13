import argparse
import json
import os
from collections.abc import Sequence
from dataclasses import asdict
from datetime import date
from pathlib import Path
from uuid import UUID

import psycopg

from bqscraper import __version__
from bqscraper.db.migrations import apply_migrations
from bqscraper.db.origin_limiter import OriginRefusedError, clear_origin_refusal
from bqscraper.health.llm import AuditConfig, run_llm_audit
from bqscraper.health.openai_client import create_openai_client
from bqscraper.health.rules import run_gate
from bqscraper.parser_repair import REPAIR_FIELDS, ParserRepairError, propose_parser_repair
from bqscraper.publish import publish_run
from bqscraper.reparse import reparse_published_run
from bqscraper.report import export_published_run
from bqscraper.retention import prune_retained_data
from bqscraper.runner import LiveCrawlError, run_live_crawl


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bqscraper",
        description="Scrape diy.com products into PostgreSQL with data-health checks.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    migrate = commands.add_parser("migrate", help="apply pending database migrations")
    _add_database_url(migrate)

    health = commands.add_parser("health", help="evaluate the rule gate for a collected run")
    _add_database_url(health)
    health.add_argument("--run", dest="run_id", type=UUID, required=True)
    health.add_argument(
        "--quarantine-records",
        action="store_true",
        help="isolate invalid records; retain whole-run coverage and field-fill gates",
    )

    run = commands.add_parser(
        "run",
        help="crawl live B&Q category pages with the configured robots and origin policies",
    )
    _add_database_url(run)
    run.add_argument(
        "--category",
        action="append",
        required=True,
        help="bare diy.com category URL ending in .cat; repeat for multiple categories",
    )
    run.add_argument("--request-delay", type=float, default=1.0)
    run.add_argument("--archive-root", type=Path, default=Path("data/raw"))

    llm_audit = commands.add_parser(
        "llm-audit", help="run a bounded, advisory OpenAI audit of a frozen run"
    )
    _add_database_url(llm_audit)
    llm_audit.add_argument("--run", dest="run_id", type=UUID, required=True)
    llm_audit.add_argument(
        "--model",
        required=True,
        help="OpenAI model supporting structured output",
    )

    repair = commands.add_parser(
        "repair-parser",
        help="propose and validate a CSS selector against archived pages",
    )
    _add_database_url(repair)
    repair.add_argument("--run", dest="run_id", type=UUID, required=True)
    repair.add_argument("--field", choices=REPAIR_FIELDS, required=True)
    repair.add_argument("--model", required=True, help="OpenAI model supporting structured output")
    repair.add_argument("--archive-root", type=Path, default=Path("data/raw"))
    repair.add_argument(
        "--check-known",
        action="store_true",
        help="test against saved values instead of looking for extraction failures",
    )

    publish = commands.add_parser("publish", help="publish a run accepted by the rule gate")
    _add_database_url(publish)
    publish.add_argument("--run", dest="run_id", type=UUID, required=True)

    report = commands.add_parser("report", help="export a published run")
    _add_database_url(report)
    report.add_argument("--run", dest="run_id", type=UUID, required=True)
    report.add_argument("--output", type=Path, default=Path("data/runs"))

    origin = commands.add_parser("origin", help="manage recorded origin refusals")
    origin_commands = origin.add_subparsers(dest="origin_command", required=True)
    clear = origin_commands.add_parser("clear", help="record an operator-cleared refusal")
    _add_database_url(clear)
    clear.add_argument("--origin", required=True)
    clear.add_argument("--cleared-by", required=True)

    retention = commands.add_parser("retention", help="prune expired run data and raw pages")
    _add_database_url(retention)
    retention.add_argument("--archive-root", type=Path, default=Path("data/raw"))
    retention.add_argument("--batch-size", type=int, default=1_000)
    retention.add_argument("--max-batches", type=int, default=10)

    reparse = commands.add_parser("reparse", help="reprocess retained product captures")
    _add_database_url(reparse)
    reparse.add_argument("--source-run", type=UUID, required=True)
    reparse.add_argument("--archive-root", type=Path, default=Path("data/raw"))
    reparse.add_argument("--run-date", type=date.fromisoformat)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.database_url:
        parser.error("set DATABASE_URL or pass --database-url")
    if args.command in {"llm-audit", "repair-parser"} and not os.environ.get("OPENAI_API_KEY"):
        parser.error("set OPENAI_API_KEY in the process environment to run this command")

    with psycopg.connect(args.database_url) as connection:
        if args.command == "migrate":
            versions = apply_migrations(connection)
            formatted = ", ".join(f"{version:04d}" for version in versions) or "none"
            print(f"Applied migrations: {formatted}")
            return 0
        if args.command == "run":
            try:
                result = run_live_crawl(
                    connection,
                    category_urls=args.category,
                    archive_root=args.archive_root,
                    request_delay_seconds=args.request_delay,
                )
            except OriginRefusedError as exc:
                print(json.dumps({"status": "refused", "reason": str(exc)}, sort_keys=True))
                return 1
            except LiveCrawlError as exc:
                print(json.dumps({"status": "error", "reason": str(exc)}, sort_keys=True))
                return 1
            except ValueError as exc:
                print(json.dumps({"status": "error", "reason": str(exc)}, sort_keys=True))
                return 1
            print(
                json.dumps(
                    {
                        "run_id": result.run_id,
                        "gate_status": result.gate.status,
                        "products": result.products,
                        "categories": result.categories,
                        "published": False,
                    },
                    default=str,
                    sort_keys=True,
                )
            )
            return 0 if result.gate.status == "passed" else 1
        if args.command == "health":
            gate_result = (
                run_gate(connection, args.run_id, quarantine_records=True)
                if args.quarantine_records
                else run_gate(connection, args.run_id)
            )
            print(
                json.dumps(
                    {
                        "execution_id": gate_result.execution_id,
                        "run_id": gate_result.run_id,
                        "status": gate_result.status,
                        "required_checks": gate_result.required_checks,
                    },
                    default=str,
                    sort_keys=True,
                )
            )
            return 0 if gate_result.status == "passed" else 1
        if args.command == "llm-audit":
            with create_openai_client() as client:
                audit_result = run_llm_audit(
                    connection,
                    args.run_id,
                    client=client,
                    model=args.model,
                    config=AuditConfig(max_items=20, batch_size=20, max_batches=1),
                )
            print(
                json.dumps(
                    {
                        "execution_id": audit_result.execution_id,
                        "run_id": audit_result.run_id,
                        "status": audit_result.status,
                        "items": audit_result.items,
                        "batches": audit_result.batches,
                        "input_tokens": audit_result.input_tokens,
                        "output_tokens": audit_result.output_tokens,
                        "reason": audit_result.reason,
                    },
                    default=str,
                    sort_keys=True,
                )
            )
            return 0 if audit_result.status == "complete" else 1
        if args.command == "repair-parser":
            try:
                with create_openai_client() as client:
                    repair_result = propose_parser_repair(
                        connection,
                        args.run_id,
                        args.field,
                        archive_root=args.archive_root,
                        client=client,
                        model=args.model,
                        check_known=args.check_known,
                    )
            except ParserRepairError as exc:
                print(json.dumps({"status": "error", "reason": str(exc)}, sort_keys=True))
                return 1
            print(json.dumps(asdict(repair_result), default=str, sort_keys=True))
            return 0 if repair_result.status == "needs_human_review" else 1
        if args.command == "publish":
            publication_result = publish_run(connection, args.run_id)
            print(
                json.dumps(
                    {
                        "run_id": publication_result.run_id,
                        "newly_published": publication_result.newly_published,
                        "versions_created": publication_result.versions_created,
                        "events_created": publication_result.events_created,
                    },
                    default=str,
                    sort_keys=True,
                )
            )
            return 0
        if args.command == "report":
            exported = export_published_run(connection, args.run_id, args.output)
            print(f"Exported run to {exported.directory}")
            return 0
        if args.command == "origin" and args.origin_command == "clear":
            cleared = clear_origin_refusal(
                connection,
                args.origin,
                cleared_by=args.cleared_by,
            )
            print("Origin refusal cleared." if cleared else "No active origin refusal found.")
            return 0
        if args.command == "retention":
            retention_result = prune_retained_data(
                connection,
                args.archive_root,
                batch_size=args.batch_size,
                max_batches=args.max_batches,
            )
            print(
                json.dumps(
                    {
                        "deleted_rows": dict(retention_result.deleted_rows),
                        "deleted_archive_objects": len(retention_result.archive.deleted_objects),
                        "deleted_temporary_files": len(
                            retention_result.archive.deleted_temporary_files
                        ),
                    },
                    sort_keys=True,
                )
            )
            return 0
        if args.command == "reparse":
            reparse_result = reparse_published_run(
                connection,
                args.source_run,
                archive_root=args.archive_root,
                run_date=args.run_date,
            )
            print(
                json.dumps(
                    {
                        "source_run_id": reparse_result.source_run_id,
                        "run_id": reparse_result.run_id,
                        "gate_status": reparse_result.gate.status,
                        "published": reparse_result.publication is not None,
                    },
                    default=str,
                    sort_keys=True,
                )
            )
            return 0 if reparse_result.gate.status == "passed" else 1
    parser.error("unsupported command")
    return 2


def _add_database_url(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL"),
        help="PostgreSQL connection string (defaults to DATABASE_URL)",
    )
