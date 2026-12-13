"""Per-retailer run coordination, fencing, seeding, and collection."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from bqscraper.db.frontier import NewTask, enqueue_tasks_in_transaction
from bqscraper.parse.offers import PRIMARY_OFFER_POLICY_VERSION
from bqscraper.urls import canonicalize_url

RunKind = Literal["scheduled", "manual", "canary", "reparse"]
_HASH_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_ADVISORY_LOCK_SQL = """
SELECT pg_try_advisory_lock(
    hashtextextended('bqscraper:retailer:' || %s::text, 0)
)
"""
_ADVISORY_UNLOCK_SQL = """
SELECT pg_advisory_unlock(
    hashtextextended('bqscraper:retailer:' || %s::text, 0)
)
"""


class CoordinatorError(RuntimeError):
    """A coordinator operation cannot proceed safely."""


class CoordinatorBusyError(CoordinatorError):
    """Another coordinator currently owns the retailer lock."""


class CoordinatorLockLostError(CoordinatorError):
    """This coordinator no longer owns the current fencing generation."""


class RunConfigMismatchError(CoordinatorError):
    """An unfinished run exists with incompatible configuration."""

    def __init__(self, run_id: UUID) -> None:
        self.run_id = run_id
        super().__init__(f"run {run_id} has a different configuration; abort it before starting")


class CollectionNotReadyError(CoordinatorError):
    """Discovery or task processing is incomplete, so the run cannot be frozen."""

    def __init__(self, *, pending_tasks: int, incomplete_categories: int) -> None:
        self.pending_tasks = pending_tasks
        self.incomplete_categories = incomplete_categories
        super().__init__(
            "run is not ready for collection "
            f"({pending_tasks} non-terminal tasks, {incomplete_categories} incomplete categories)"
        )


@dataclass(frozen=True)
class CategorySeed:
    url: str
    name: str
    priority: int = 10


@dataclass(frozen=True)
class RunSpec:
    retailer_id: UUID
    run_date: date
    kind: RunKind
    categories: tuple[CategorySeed, ...]
    scope: Mapping[str, object]
    robots_hash: str
    context_key: str = "default"
    parser_version: str = "unknown"
    offer_policy_version: int = PRIMARY_OFFER_POLICY_VERSION
    hash_schema_version: int = 1
    source_run_id: UUID | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("scheduled", "manual", "canary", "reparse"):
            raise ValueError(f"unsupported run kind: {self.kind}")
        if not self.categories:
            raise ValueError("a run must have at least one category")
        if not self.context_key.strip():
            raise ValueError("context_key cannot be empty")
        if not self.parser_version.strip():
            raise ValueError("parser_version cannot be empty")
        if self.offer_policy_version <= 0 or self.hash_schema_version <= 0:
            raise ValueError("policy and hash schema versions must be positive")
        if not _HASH_PATTERN.fullmatch(self.robots_hash):
            raise ValueError("robots_hash must be a lowercase SHA-256 digest")
        canonical_categories = self._canonical_categories()
        if len({url for _, url in canonical_categories}) != len(canonical_categories):
            raise ValueError("run categories must have unique canonical URLs")
        for category, _ in canonical_categories:
            if not category.name.strip():
                raise ValueError("category names cannot be empty")
            if not -32768 <= category.priority <= 32767:
                raise ValueError("category priority must fit a PostgreSQL smallint")
        _canonical_json(dict(self.scope))

    @property
    def scope_json(self) -> dict[str, object]:
        return {
            "definition": dict(self.scope),
            "categories": [
                {"url": url, "name": category.name, "priority": category.priority}
                for category, url in self._canonical_categories()
            ],
        }

    @property
    def scope_hash(self) -> str:
        return _sha256(self.scope_json)

    @property
    def config_hash(self) -> str:
        return _sha256(
            {
                "scope_hash": self.scope_hash,
                "context_key": self.context_key,
                "kind": self.kind,
                "parser_version": self.parser_version,
                "offer_policy_version": self.offer_policy_version,
                "hash_schema_version": self.hash_schema_version,
                "robots_hash": self.robots_hash,
                "source_run_id": str(self.source_run_id) if self.source_run_id else None,
            }
        )

    def _canonical_categories(self) -> tuple[tuple[CategorySeed, str], ...]:
        categories: list[tuple[CategorySeed, str]] = []
        for category in self.categories:
            canonical = canonicalize_url(category.url)
            if canonical.product_id is not None:
                raise ValueError(f"category URL is a product URL: {category.url}")
            categories.append((category, canonical.url))
        return tuple(sorted(categories, key=lambda item: item[1]))


@dataclass(frozen=True)
class RunHandle:
    run_id: UUID
    retailer_id: UUID
    run_date: date
    coordinator_generation: int
    config_hash: str
    scope_hash: str
    resumed: bool


class Coordinator:
    """Own the retailer lock and coordinate a single durable scrape run."""

    def __init__(self, connection: Connection[Any], retailer_id: UUID) -> None:
        self._connection = connection
        self._retailer_id = retailer_id
        self._locked = False
        self._generation: int | None = None

    @property
    def generation(self) -> int | None:
        return self._generation

    def __enter__(self) -> Coordinator:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()

    def acquire(self) -> int:
        if self._locked:
            raise CoordinatorError("coordinator already holds the retailer lock")
        _require_idle(self._connection)
        with self._connection.transaction():
            row = self._connection.execute(
                _ADVISORY_LOCK_SQL,
                (self._retailer_id,),
            ).fetchone()
        if row is None or not row[0]:
            raise CoordinatorBusyError(f"another coordinator owns retailer {self._retailer_id}")
        self._locked = True

        succeeded = False
        try:
            with self._connection.transaction():
                generation = self._connection.execute(
                    """
                    UPDATE retailer
                    SET coordinator_generation = coordinator_generation + 1
                    WHERE id = %s
                    RETURNING coordinator_generation
                    """,
                    (self._retailer_id,),
                ).fetchone()
                if generation is None:
                    raise CoordinatorError(f"retailer {self._retailer_id} does not exist")
            self._generation = int(generation[0])
            succeeded = True
            return self._generation
        finally:
            if not succeeded:
                self.release()

    def release(self) -> None:
        if not self._locked:
            return
        _require_idle(self._connection)
        with self._connection.transaction():
            row = self._connection.execute(
                _ADVISORY_UNLOCK_SQL,
                (self._retailer_id,),
            ).fetchone()
        if row is None or not row[0]:
            raise CoordinatorLockLostError(f"advisory lock for {self._retailer_id} was lost")
        self._locked = False
        self._generation = None

    def create_or_resume(self, spec: RunSpec) -> RunHandle:
        self._require_lock()
        if spec.retailer_id != self._retailer_id:
            raise CoordinatorError("run spec belongs to a different retailer")
        _require_idle(self._connection)
        scope_hash = spec.scope_hash
        config_hash = spec.config_hash

        with self._connection.transaction():
            self._lock_current_retailer()
            running = self._connection.execute(
                """
                SELECT id, run_date, context_key, config_hash, scope_hash
                FROM scrape_run
                WHERE retailer_id = %s AND status = 'running'
                ORDER BY started_at DESC
                FOR UPDATE
                """,
                (self._retailer_id,),
            ).fetchall()
            if len(running) > 1:
                raise CoordinatorError("multiple unfinished runs exist for one retailer")
            if running:
                run_id, run_date, context_key, existing_config_hash, existing_scope_hash = running[
                    0
                ]
                if (
                    run_date != spec.run_date
                    or context_key != spec.context_key
                    or existing_config_hash != config_hash
                    or existing_scope_hash != scope_hash
                ):
                    raise RunConfigMismatchError(run_id)
                self._connection.execute(
                    """
                    UPDATE scrape_run
                    SET coordinator_generation = %s
                    WHERE id = %s AND retailer_id = %s AND status = 'running'
                    """,
                    (self._generation, run_id, self._retailer_id),
                )
                resumed = True
            else:
                run_id = self._create_run(spec, scope_hash, config_hash)
                resumed = False
            self._seed_categories(spec, run_id)

        return RunHandle(
            run_id=run_id,
            retailer_id=self._retailer_id,
            run_date=spec.run_date,
            coordinator_generation=self._require_generation(),
            config_hash=config_hash,
            scope_hash=scope_hash,
            resumed=resumed,
        )

    def collect(self, run_id: UUID) -> None:
        self._require_lock()
        _require_idle(self._connection)
        with self._connection.transaction():
            self._lock_current_retailer()
            run = self._connection.execute(
                """
                SELECT status, coordinator_generation
                FROM scrape_run
                WHERE id = %s AND retailer_id = %s
                FOR UPDATE
                """,
                (run_id, self._retailer_id),
            ).fetchone()
            if run is None:
                raise CoordinatorError(f"run {run_id} does not exist for this retailer")
            if run[0] != "running" or int(run[1]) != self._require_generation():
                raise CoordinatorLockLostError(f"run {run_id} is not current and running")

            category_counts = self._connection.execute(
                """
                SELECT count(*), count(*) FILTER (WHERE discovery_complete = false)
                FROM run_category_coverage
                WHERE retailer_id = %s AND run_date = (
                    SELECT run_date FROM scrape_run WHERE id = %s
                ) AND run_id = %s
                """,
                (self._retailer_id, run_id, run_id),
            ).fetchone()
            if category_counts is None:
                raise CoordinatorError("could not read category coverage")
            total_categories, incomplete_categories = map(int, category_counts)
            task_count = self._connection.execute(
                """
                SELECT count(*)
                FROM crawl_task
                WHERE retailer_id = %s
                  AND run_id = %s
                  AND state NOT IN ('done', 'failed_terminal', 'skipped_robots')
                """,
                (self._retailer_id, run_id),
            ).fetchone()
            if task_count is None:
                raise CoordinatorError("could not count crawl tasks")
            pending_tasks = int(task_count[0])
            if total_categories == 0 or incomplete_categories > 0 or pending_tasks > 0:
                raise CollectionNotReadyError(
                    pending_tasks=pending_tasks,
                    incomplete_categories=(incomplete_categories if total_categories else 1),
                )

            result = self._connection.execute(
                """
                UPDATE scrape_run
                SET status = 'collected', collected_at = clock_timestamp()
                WHERE id = %s
                  AND retailer_id = %s
                  AND status = 'running'
                  AND coordinator_generation = %s
                """,
                (run_id, self._retailer_id, self._require_generation()),
            )
            if result.rowcount != 1:
                raise CoordinatorLockLostError(f"run {run_id} changed during collection")

    def abort_run(self, run_id: UUID, *, reason: str) -> bool:
        self._require_lock()
        if not reason.strip():
            raise ValueError("abort reason cannot be empty")
        _require_idle(self._connection)
        with self._connection.transaction():
            self._lock_current_retailer()
            row = self._connection.execute(
                """
                UPDATE scrape_run
                SET status = 'aborted',
                    abort_reason = %s,
                    coordinator_generation = %s
                WHERE id = %s
                  AND retailer_id = %s
                  AND status IN ('running', 'collected')
                RETURNING id
                """,
                (reason, self._require_generation(), run_id, self._retailer_id),
            ).fetchone()
            return row is not None

    def _create_run(self, spec: RunSpec, scope_hash: str, config_hash: str) -> UUID:
        baseline = self._connection.execute(
            """
            SELECT id
            FROM scrape_run
            WHERE retailer_id = %s
              AND status = 'published'
              AND scope_hash = %s
              AND context_key = %s
              AND offer_policy_version = %s
              AND hash_schema_version = %s
            ORDER BY published_at DESC, id DESC
            LIMIT 1
            """,
            (
                self._retailer_id,
                scope_hash,
                spec.context_key,
                spec.offer_policy_version,
                spec.hash_schema_version,
            ),
        ).fetchone()
        run_id = uuid4()
        row = self._connection.execute(
            """
            INSERT INTO scrape_run (
                id, retailer_id, run_date, kind, source_run_id, status,
                coordinator_generation, config_hash, scope_hash, scope, context_key,
                parser_version, offer_policy_version, hash_schema_version, robots_hash,
                baseline_run_id
            )
            VALUES (
                %s, %s, %s, %s, %s, 'running', %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s
            )
            RETURNING id
            """,
            (
                run_id,
                self._retailer_id,
                spec.run_date,
                spec.kind,
                spec.source_run_id,
                self._require_generation(),
                config_hash,
                scope_hash,
                Jsonb(spec.scope_json),
                spec.context_key,
                spec.parser_version,
                spec.offer_policy_version,
                spec.hash_schema_version,
                spec.robots_hash,
                baseline[0] if baseline is not None else None,
            ),
        ).fetchone()
        if row is None or not isinstance(row[0], UUID):
            raise CoordinatorError("run creation returned no ID")
        return row[0]

    def _seed_categories(self, spec: RunSpec, run_id: UUID) -> None:
        tasks: list[NewTask] = []
        for category, url in spec._canonical_categories():
            row = self._connection.execute(
                """
                INSERT INTO category (retailer_id, url, name, active)
                VALUES (%s, %s, %s, true)
                ON CONFLICT (retailer_id, url) DO UPDATE
                SET name = EXCLUDED.name, active = true
                RETURNING id
                """,
                (self._retailer_id, url, category.name),
            ).fetchone()
            if row is None or not isinstance(row[0], UUID):
                raise CoordinatorError(f"could not resolve category {url}")
            category_id = row[0]
            self._connection.execute(
                """
                INSERT INTO run_category_coverage (
                    retailer_id, run_date, run_id, category_id
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (run_date, run_id, category_id) DO NOTHING
                """,
                (self._retailer_id, spec.run_date, run_id, category_id),
            )
            tasks.append(
                NewTask(
                    retailer_id=self._retailer_id,
                    run_date=spec.run_date,
                    run_id=run_id,
                    stage="category",
                    canonical_key=url,
                    url=url,
                    original_url=category.url,
                    category_id=category_id,
                    priority=category.priority,
                )
            )
        enqueue_tasks_in_transaction(self._connection, tasks)

    def _lock_current_retailer(self) -> None:
        row = self._connection.execute(
            """
            SELECT coordinator_generation
            FROM retailer
            WHERE id = %s
            FOR UPDATE
            """,
            (self._retailer_id,),
        ).fetchone()
        if row is None or int(row[0]) != self._require_generation():
            raise CoordinatorLockLostError("retailer fencing generation is no longer current")

    def _require_lock(self) -> None:
        if not self._locked:
            raise CoordinatorError("coordinator must hold the retailer lock")
        self._require_generation()

    def _require_generation(self) -> int:
        if self._generation is None:
            raise CoordinatorError("coordinator has not acquired a generation")
        return self._generation


def _sha256(value: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical_json(value)).hexdigest()


def _canonical_json(value: Mapping[str, object]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _require_idle(connection: Connection[Any]) -> None:
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise CoordinatorError("coordinator operation requires an idle connection")
