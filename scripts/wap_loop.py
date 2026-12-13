"""Write-Audit-Publish loop over a queue of diy.com categories.

Each cycle takes the category at the front of the queue and runs, in order:

  WRITE    discover every listing page and capture every product page (visible browser,
           paced, robots.txt honoured) into a new WARC, then import it into PostgreSQL staging
  AUDIT    deterministic rule gate, then the optional advisory LLM audit
  PUBLISH  only if the rule gate passed; a rejected run stays staged and is never published

then moves the category to the back of the queue. A category is not revisited sooner than
--min-revisit-hours; when everything is fresh the loop sleeps. It runs until Ctrl+C, and stops
for good on any refusal from the site (nothing is retried around a refusal).

Progress is logged live to the console and to <state-dir>/wap.log. The queue and the cycle in
progress (with its finished stages) live in <state-dir>/state.json, so a restart resumes the
interrupted stage rather than repeating it.

    uv run python scripts/wap_loop.py
    uv run python scripts/wap_loop.py --audit-model gpt-4o-mini
    uv run python scripts/wap_loop.py --once          # a single cycle, then exit
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent))
import import_live_profile as importer  # noqa: E402
from live_profile import final_outcomes, normalise_category_url  # noqa: E402

from bqscraper.db.migrations import apply_migrations  # noqa: E402
from bqscraper.health.llm import AuditConfig, run_llm_audit  # noqa: E402
from bqscraper.health.openai_client import create_openai_client  # noqa: E402
from bqscraper.health.rules import GateResult, run_gate  # noqa: E402
from bqscraper.publish import publish_run  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
LOG = logging.getLogger("wap")
CRAWL_PASSES = 2  # a second pass retries only pages that failed transiently
FAILURE_BACKOFF = timedelta(minutes=15)
MAX_CONSECUTIVE_FAILURES = 3


class Refused(Exception):
    """The site refused us (or robots.txt was unavailable): stop the whole loop."""


class CycleSkipped(Exception):
    """This category cannot be captured completely right now; move on to the next one."""


# --- state -----------------------------------------------------------------------------------


def read_categories(path: Path) -> list[str]:
    categories: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            url = normalise_category_url(line)
            if url not in categories:
                categories.append(url)
    if not categories:
        raise ValueError(f"no categories in {path}")
    return categories


def reconcile_queue(queue: list[str], categories: list[str]) -> list[str]:
    """Keep the existing rotation order, drop removed categories, append new ones."""
    kept = [url for url in queue if url in categories]
    return kept + [url for url in categories if url not in kept]


def load_state(path: Path) -> dict[str, Any]:
    if path.is_file():
        state: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return state
    return {"queue": [], "last_visit": {}, "current": None}


def save_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def rotate(state: dict[str, Any], category: str) -> None:
    state["queue"] = [url for url in state["queue"] if url != category] + [category]
    state["last_visit"][category] = datetime.now(UTC).isoformat(timespec="seconds")
    state["current"] = None


# --- helpers ---------------------------------------------------------------------------------


def setup_logging(log_path: Path) -> None:
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    for handler in (
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_path, encoding="utf-8"),
    ):
        handler.setFormatter(formatter)
        LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)


def load_dotenv(names: tuple[str, ...]) -> None:
    """Fill missing variables from .env without ever logging their values."""
    env_file = REPO / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in names and not os.environ.get(key):
            os.environ[key] = value.strip().strip("\"'")


def stream(label: str, arguments: list[str]) -> int:
    """Run a profiler command, logging each output line as it appears."""
    command = [sys.executable, str(REPO / "scripts" / "live_profile.py"), *arguments]
    env = os.environ | {"PYTHONUNBUFFERED": "1"}
    with subprocess.Popen(
        command,
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            LOG.info("  [%s] %s", label, line.rstrip())
        return process.wait()


def outcome_counts(profile: Path) -> Counter[str]:
    results = profile / "results.jsonl"
    return Counter(final_outcomes(results).values()) if results.is_file() else Counter()


def warc_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def sleep_until(moment: datetime, reason: str) -> None:
    LOG.info("sleeping until %s (%s)", moment.astimezone().strftime("%Y-%m-%d %H:%M"), reason)
    while (remaining := (moment - datetime.now(UTC)).total_seconds()) > 0:
        time.sleep(min(remaining, 60))


# --- stages ----------------------------------------------------------------------------------


def write_capture(
    current: dict[str, Any], args: argparse.Namespace, save: Callable[[], None]
) -> None:
    category, profile = current["category"], Path(current["profile"])
    done: list[str] = current["stages_done"]

    if "discover" not in done:
        LOG.info("WRITE 1/3  discover listing pages")
        code = stream(
            "discover",
            [
                "discover",
                "--category",
                category,
                "--out",
                str(profile),
                "--max-pages",
                str(args.max_pages),
                "--delay",
                str(args.delay),
            ],
        )
        if code == 2 or outcome_counts(profile).get("refused"):
            raise Refused("refused during discovery (or robots.txt unavailable)")
        categories_file = profile / "categories.json"
        captured = (
            json.loads(categories_file.read_text("utf-8")) if categories_file.is_file() else []
        )
        if code != 0 or not captured:
            raise CycleSkipped(f"discovery did not complete (exit {code})")
        urls = json.loads((profile / "urls.json").read_text("utf-8"))["urls"]
        LOG.info(
            "WRITE 1/3  done: %d listing pages, %d products (site says %s)",
            len(captured[0]["pages"]),
            len(urls),
            captured[0].get("advertised_total"),
        )
        done.append("discover")
        save()

    if "crawl" not in done:
        for attempt in range(1, CRAWL_PASSES + 1):
            LOG.info("WRITE 2/3  capture product pages (pass %d/%d)", attempt, CRAWL_PASSES)
            code = stream(
                "crawl",
                [
                    "crawl",
                    "--urls",
                    str(profile / "urls.json"),
                    "--out",
                    str(profile),
                    "--max",
                    "1000000",
                    "--delay",
                    str(args.delay),
                    "--max-cooldowns",
                    "0",
                ],
            )
            counts = outcome_counts(profile)
            if code == 2 or counts.get("refused"):
                raise Refused("refused during product capture (or robots.txt unavailable)")
            urls = json.loads((profile / "urls.json").read_text("utf-8"))["urls"]
            final = final_outcomes(profile / "results.jsonl")
            pending = [u for u in urls if final.get(u) in (None, "transient")]
            LOG.info("WRITE 2/3  outcomes so far: %s; %d still pending", dict(counts), len(pending))
            if not pending:
                break
        else:
            raise CycleSkipped(f"{len(pending)} product pages still failing after retries")
        done.append("crawl")
        save()


def import_and_gate(
    connection: psycopg.Connection[Any], current: dict[str, Any], args: argparse.Namespace
) -> tuple[UUID, str]:
    """Load the capture into staging and run the rule gate; idempotent across restarts."""
    profile = Path(current["profile"])
    if current.get("run_id"):
        run_id = UUID(current["run_id"])
    else:
        archive_hash = warc_sha256(profile / "pages.warc.gz")
        with connection.transaction():
            row = connection.execute(
                """
                SELECT id FROM scrape_run
                WHERE stats -> 'capture' ->> 'capture_archive_sha256' = %s
                  AND parser_version = %s
                  AND status <> 'aborted'
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (archive_hash, importer.PARSER_VERSION),
            ).fetchone()
        if row is not None and row[0] is not None:
            run_id = row[0]
            LOG.info("WRITE 3/3  capture already imported as run %s", run_id)
        else:
            LOG.info("WRITE 3/3  import into PostgreSQL staging (replays the WARC offline)")
            started = time.monotonic()
            try:
                result = importer.create_profile_run(
                    connection, profile=profile, archive_root=args.object_root, cycle=True
                )
            except ValueError as exc:
                raise CycleSkipped(f"capture is not importable: {exc}") from exc
            LOG.info(
                "WRITE 3/3  run %s staged in %.0f s", result.run_id, time.monotonic() - started
            )
            log_gate(result)
            return result.run_id, result.status

    with connection.transaction():
        status_row = connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s", (run_id,)
        ).fetchone()
    status = status_row[0] if status_row else None
    if status == "running":
        LOG.info("WRITE 3/3  resuming the interrupted import of run %s", run_id)
        result = importer.create_profile_run(
            connection, profile=profile, archive_root=args.object_root, cycle=True
        )
    elif status == "collected":
        LOG.info("AUDIT 1/2  rule gate (resumed)")
        result = run_gate(connection, run_id, quarantine_records=True)
    else:
        return run_id, "passed" if status in ("accepted", "published") else "failed"
    log_gate(result)
    return result.run_id, result.status


def log_gate(result: GateResult) -> None:
    LOG.info("AUDIT 1/2  rule gate: %s", result.status.upper())
    for check in result.results:
        if check.name == "record_quality":
            LOG.info(
                "    records: %s healthy, %s quarantined; healthy coverage %s%% (minimum %s%%)",
                check.details["healthy_products"],
                check.details["quarantined_products"],
                check.metric,
                check.threshold,
            )
        if check.status == "passed":
            continue
        LOG.info(
            "    %-26s %-14s metric=%s threshold=%s%s",
            check.name,
            check.status,
            check.metric,
            check.threshold,
            "  (blocking)" if check.blocking else "",
        )
        if check.name == "field_fill":
            LOG.info("    field coverage: %s", check.details["fill_pct"])


def llm_audit(connection: psycopg.Connection[Any], run_id: UUID, model: str) -> None:
    if not model:
        LOG.info("AUDIT 2/2  LLM audit skipped (no --audit-model)")
        return
    if not os.environ.get("OPENAI_API_KEY"):
        LOG.info("AUDIT 2/2  LLM audit skipped (OPENAI_API_KEY not set)")
        return
    LOG.info("AUDIT 2/2  LLM audit with %s (advisory, never blocks)", model)
    try:
        with create_openai_client() as client:
            audit = run_llm_audit(
                connection,
                run_id,
                client=client,
                model=model,
                config=AuditConfig(max_items=20, batch_size=20, max_batches=1),
            )
    except Exception as exc:  # advisory: an audit failure must not stop the pipeline
        LOG.warning("AUDIT 2/2  LLM audit failed: %s", exc)
        return
    LOG.info(
        "AUDIT 2/2  LLM audit %s: %d items, %d in / %d out tokens%s",
        audit.status,
        audit.items,
        audit.input_tokens,
        audit.output_tokens,
        f" ({audit.reason})" if audit.reason else "",
    )


def publish(connection: psycopg.Connection[Any], run_id: UUID, gate: str) -> None:
    if gate != "passed":
        LOG.warning(
            "PUBLISH    skipped: rule gate %s; run %s stays staged (rejected)", gate, run_id
        )
        return
    result = publish_run(connection, run_id)
    LOG.info(
        "PUBLISH    run %s published: %d new versions, %d events",
        run_id,
        result.versions_created,
        result.events_created,
    )


def run_cycle(args: argparse.Namespace, state: dict[str, Any], save: Callable[[], None]) -> None:
    current = state["current"]
    if current.get("parser_version") != importer.PARSER_VERSION:
        stale = {"gate", "llm_audit", "publish"}
        if stale.intersection(current["stages_done"]) or current.get("run_id"):
            LOG.info("CYCLE      parser changed; re-import saved capture with current rules")
            current["stages_done"] = [s for s in current["stages_done"] if s not in stale]
            current.pop("run_id", None)
            current.pop("gate", None)
        current["parser_version"] = importer.PARSER_VERSION
        save()
    profile = Path(current["profile"])
    LOG.info("=" * 78)
    LOG.info("CYCLE      %s", current["category"])
    LOG.info("           profile %s; stages done: %s", profile, current["stages_done"] or "none")
    started = time.monotonic()

    write_capture(current, args, save)

    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        if "gate" not in current["stages_done"]:
            run_id, gate = import_and_gate(connection, current, args)
            current |= {"run_id": str(run_id), "gate": gate}
            current["stages_done"].append("gate")
            save()
        run_id, gate = UUID(current["run_id"]), current["gate"]
        with connection.transaction():
            counts = connection.execute(
                """
                SELECT issue ->> 'code', count(*)
                FROM run_product
                CROSS JOIN LATERAL jsonb_array_elements(
                    COALESCE(error -> 'extraction_issues', '[]'::jsonb)
                ) AS issue
                WHERE run_id = %s
                  AND issue ->> 'code' IN ('invalid_ean', 'duplicate_source_offer_removed')
                GROUP BY 1
                """,
                (run_id,),
            ).fetchall()
        LOG.info("AUDIT      source normalization issues (retained for audit): %s", dict(counts))
        if "llm_audit" not in current["stages_done"]:
            llm_audit(connection, run_id, args.audit_model)
            current["stages_done"].append("llm_audit")
            save()
        if "publish" not in current["stages_done"]:
            publish(connection, run_id, gate)
            current["stages_done"].append("publish")
            save()

    size_mb = sum(p.stat().st_size for p in profile.rglob("*") if p.is_file()) / 1e6
    LOG.info(
        "CYCLE      finished in %.1f min; gate %s; raw capture %.0f MB",
        (time.monotonic() - started) / 60,
        gate,
        size_mb,
    )


# --- main loop -------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--categories", type=Path, default=REPO / "scripts" / "wap_categories.txt")
    parser.add_argument("--state-dir", type=Path, default=REPO / "data" / "raw" / "wap")
    parser.add_argument("--min-revisit-hours", type=float, default=24)
    parser.add_argument("--delay", type=float, default=2, help="seconds between page requests")
    parser.add_argument("--max-pages", type=int, default=300, help="listing pages per category")
    parser.add_argument("--audit-model", default="", help="OpenAI model for the advisory audit")
    parser.add_argument("--once", action="store_true", help="run one cycle, then exit")
    args = parser.parse_args(argv)

    args.state_dir.mkdir(parents=True, exist_ok=True)
    args.object_root = args.state_dir / "objects"
    setup_logging(args.state_dir / "wap.log")
    load_dotenv(("DATABASE_URL", "OPENAI_API_KEY"))
    if not os.environ.get("DATABASE_URL"):
        LOG.error("DATABASE_URL is not set (environment or .env)")
        return 1
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        applied = apply_migrations(connection)
    LOG.info("WAP loop started; migrations applied: %s", applied or "none pending")

    state_path = args.state_dir / "state.json"
    state = load_state(state_path)
    failures = 0
    while True:
        categories = read_categories(args.categories)
        queue = reconcile_queue(state["queue"], categories)
        if queue != state["queue"]:
            LOG.info("queue: %d categories, next: %s", len(queue), queue[0])
        state["queue"] = queue
        current = state["current"]
        if current is not None and current["category"] not in categories:
            LOG.warning("dropping in-progress cycle for removed category %s", current["category"])
            state["current"] = current = None
        if current is None:
            category = queue[0]
            last = state["last_visit"].get(category)
            if last:
                due = datetime.fromisoformat(last) + timedelta(hours=args.min_revisit_hours)
                if due > datetime.now(UTC):
                    save_state(state_path, state)
                    try:
                        sleep_until(due, f"{category.rsplit('/', 1)[-1]} was visited at {last}")
                    except KeyboardInterrupt:
                        LOG.info("stopped by operator while idle")
                        return 130
                    continue
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            slug = category.rsplit("/", 1)[-1].removesuffix(".cat")
            state["current"] = {
                "category": category,
                "profile": str(args.state_dir / slug / stamp),
                "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "stages_done": [],
            }
        save_state(state_path, state)

        try:
            run_cycle(args, state, lambda: save_state(state_path, state))
            failures = 0
            rotate(state, state["current"]["category"])
        except Refused as exc:
            save_state(state_path, state)
            LOG.error("STOP: %s. Nothing is retried around a refusal; re-run later to resume.", exc)
            return 2
        except CycleSkipped as exc:
            LOG.warning(
                "SKIP: %s; moving on (capture kept at %s)", exc, state["current"]["profile"]
            )
            rotate(state, state["current"]["category"])
        except KeyboardInterrupt:
            save_state(state_path, state)
            LOG.info("stopped by operator; state saved, re-run to resume this stage")
            return 130
        except Exception:
            failures += 1
            save_state(state_path, state)
            LOG.exception("cycle failed (%d/%d in a row)", failures, MAX_CONSECUTIVE_FAILURES)
            if failures >= MAX_CONSECUTIVE_FAILURES:
                LOG.error("STOP: too many consecutive failures; fix the cause, then re-run")
                return 1
            try:
                sleep_until(datetime.now(UTC) + FAILURE_BACKOFF * failures, "back-off, then retry")
            except KeyboardInterrupt:
                LOG.info("stopped by operator during back-off")
                return 130
            continue
        save_state(state_path, state)
        if args.once:
            LOG.info("--once: exiting after one cycle")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
