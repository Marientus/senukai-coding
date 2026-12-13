"""PostgreSQL-backed crawl task queue with leases and fenced completion."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

TaskStage = Literal["robots", "category", "product"]
CompletedTaskState = Literal["done", "skipped_robots"]
FailedTaskState = Literal["retry_wait", "failed_terminal"]


class FrontierError(RuntimeError):
    """A frontier operation cannot be completed safely."""


class LeaseLostError(FrontierError):
    """The task lease is stale, expired, or no longer belongs to a running run."""


@dataclass(frozen=True)
class NewTask:
    retailer_id: UUID
    run_date: date
    run_id: UUID
    stage: TaskStage
    canonical_key: str
    url: str
    original_url: str
    category_id: UUID | None = None
    priority: int = 100
    max_attempts: int = 3


@dataclass(frozen=True)
class TaskLease:
    id: UUID
    retailer_id: UUID
    run_date: date
    run_id: UUID
    stage: TaskStage
    canonical_key: str
    url: str
    original_url: str
    category_id: UUID | None
    priority: int
    attempts: int
    max_attempts: int
    lease_token: UUID
    lease_expires_at: datetime
    coordinator_generation: int


def enqueue_tasks(connection: Connection[Any], tasks: Iterable[NewTask]) -> int:
    """Insert new tasks while preserving the first URL for each canonical task key."""
    _require_idle(connection)
    with connection.transaction():
        return enqueue_tasks_in_transaction(connection, tasks)


def enqueue_tasks_in_transaction(
    connection: Connection[Any],
    tasks: Iterable[NewTask],
) -> int:
    """Insert tasks inside an existing transaction, for fenced worker completion."""
    if connection.info.transaction_status == TransactionStatus.IDLE:
        raise FrontierError("transactional task enqueue requires an active transaction")
    inserted = 0
    for task in tasks:
        result = connection.execute(
            """
            INSERT INTO crawl_task (
                retailer_id, run_date, run_id, stage, canonical_key,
                url, original_url, category_id, priority, max_attempts
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (run_id, stage, canonical_key) DO NOTHING
            """,
            (
                task.retailer_id,
                task.run_date,
                task.run_id,
                task.stage,
                task.canonical_key,
                task.url,
                task.original_url,
                task.category_id,
                task.priority,
                task.max_attempts,
            ),
        )
        inserted += result.rowcount
    return inserted


def claim_tasks(
    connection: Connection[Any],
    *,
    run_id: UUID,
    limit: int = 1,
    lease_duration: timedelta = timedelta(minutes=2),
    stages: tuple[TaskStage, ...] | None = None,
) -> tuple[TaskLease, ...]:
    """Claim ready tasks in a short transaction, skipping work locked by other workers."""
    if limit <= 0:
        raise ValueError("limit must be positive")
    if lease_duration <= timedelta(0):
        raise ValueError("lease_duration must be positive")
    _require_idle(connection)

    with connection.transaction():
        run_owner = connection.execute(
            "SELECT retailer_id FROM scrape_run WHERE id = %s",
            (run_id,),
        ).fetchone()
        if run_owner is None:
            return ()
        retailer_id = run_owner[0]
        retailer = connection.execute(
            "SELECT coordinator_generation FROM retailer WHERE id = %s FOR SHARE",
            (retailer_id,),
        ).fetchone()
        if retailer is None:
            return ()
        current_generation = int(retailer[0])
        run = connection.execute(
            """
            SELECT coordinator_generation
            FROM scrape_run
            WHERE id = %s
              AND retailer_id = %s
              AND status = 'running'
              AND coordinator_generation = %s
            FOR SHARE
            """,
            (run_id, retailer_id, current_generation),
        ).fetchone()
        if run is None:
            return ()
        coordinator_generation = int(run[0])

        connection.execute(
            """
            UPDATE crawl_task
            SET state = 'failed_terminal',
                lease_token = NULL,
                lease_expires_at = NULL,
                last_error = COALESCE(
                    last_error,
                    '{"reason":"lease_expired_after_max_attempts"}'::jsonb
                )
            WHERE run_id = %s
              AND state = 'leased'
              AND lease_expires_at <= clock_timestamp()
              AND attempts >= max_attempts
              AND (%s::text[] IS NULL OR stage = ANY(%s::text[]))
            """,
            (
                run_id,
                list(stages) if stages is not None else None,
                list(stages) if stages is not None else None,
            ),
        )
        rows = connection.execute(
            """
            WITH candidates AS (
                SELECT id
                FROM crawl_task
                WHERE run_id = %s
                  AND (%s::text[] IS NULL OR stage = ANY(%s::text[]))
                  AND attempts < max_attempts
                  AND (
                      (
                          state IN ('pending', 'retry_wait')
                          AND next_attempt_at <= clock_timestamp()
                      )
                      OR (
                          state = 'leased'
                          AND lease_expires_at <= clock_timestamp()
                      )
                  )
                ORDER BY priority, id
                FOR UPDATE SKIP LOCKED
                LIMIT %s
            )
            UPDATE crawl_task AS task
            SET state = 'leased',
                attempts = task.attempts + 1,
                lease_token = gen_random_uuid(),
                lease_expires_at = clock_timestamp() + %s
            FROM candidates
            WHERE task.id = candidates.id
            RETURNING
                task.id, task.retailer_id, task.run_date, task.run_id,
                task.stage, task.canonical_key, task.url, task.original_url,
                task.category_id, task.priority, task.attempts, task.max_attempts,
                task.lease_token, task.lease_expires_at
            """,
            (
                run_id,
                list(stages) if stages is not None else None,
                list(stages) if stages is not None else None,
                limit,
                lease_duration,
            ),
        ).fetchall()

    claimed = tuple(
        TaskLease(
            id=row[0],
            retailer_id=row[1],
            run_date=row[2],
            run_id=row[3],
            stage=row[4],
            canonical_key=row[5],
            url=row[6],
            original_url=row[7],
            category_id=row[8],
            priority=row[9],
            attempts=row[10],
            max_attempts=row[11],
            lease_token=row[12],
            lease_expires_at=row[13],
            coordinator_generation=coordinator_generation,
        )
        for row in rows
    )
    return tuple(sorted(claimed, key=lambda task: (task.priority, task.id.int)))


def heartbeat_task(
    connection: Connection[Any],
    lease: TaskLease,
    *,
    lease_duration: timedelta = timedelta(minutes=2),
) -> datetime:
    """Extend a live lease only while its run and coordinator generation remain current."""
    if lease_duration <= timedelta(0):
        raise ValueError("lease_duration must be positive")
    _require_idle(connection)
    with connection.transaction():
        _lock_current_lease(connection, lease)
        row = connection.execute(
            """
            UPDATE crawl_task AS task
            SET lease_expires_at = clock_timestamp() + %s
            FROM scrape_run AS run
            JOIN retailer AS retailer ON retailer.id = run.retailer_id
            WHERE task.id = %s
              AND task.state = 'leased'
              AND task.lease_token = %s
              AND task.lease_expires_at > clock_timestamp()
              AND run.id = task.run_id
              AND run.retailer_id = task.retailer_id
              AND run.run_date = task.run_date
              AND run.status = 'running'
              AND run.coordinator_generation = %s
              AND retailer.coordinator_generation = run.coordinator_generation
            RETURNING task.lease_expires_at
            """,
            (
                lease_duration,
                lease.id,
                lease.lease_token,
                lease.coordinator_generation,
            ),
        ).fetchone()
        if row is None:
            raise LeaseLostError(f"lease for task {lease.id} is no longer current")
        expiry = row[0]
        if not isinstance(expiry, datetime):
            raise FrontierError("database returned an invalid lease expiry")
        return expiry


@contextmanager
def fenced_completion(
    connection: Connection[Any],
    lease: TaskLease,
    *,
    final_state: CompletedTaskState = "done",
) -> Iterator[TaskLease]:
    """Commit task writes only if the lease and its run are still valid at completion."""
    if final_state not in ("done", "skipped_robots"):
        raise ValueError(f"invalid completion state: {final_state}")
    _require_idle(connection)
    with connection.transaction():
        _lock_current_lease(connection, lease)
        yield lease
        result = connection.execute(
            """
            UPDATE crawl_task AS task
            SET state = %s,
                lease_token = NULL,
                lease_expires_at = NULL,
                last_error = NULL
            FROM scrape_run AS run
            JOIN retailer AS retailer ON retailer.id = run.retailer_id
            WHERE task.id = %s
              AND task.state = 'leased'
              AND task.lease_token = %s
              AND task.lease_expires_at > clock_timestamp()
              AND run.id = task.run_id
              AND run.retailer_id = task.retailer_id
              AND run.run_date = task.run_date
              AND run.status = 'running'
              AND run.coordinator_generation = %s
              AND retailer.coordinator_generation = run.coordinator_generation
            """,
            (final_state, lease.id, lease.lease_token, lease.coordinator_generation),
        )
        if result.rowcount != 1:
            raise LeaseLostError(f"lease for task {lease.id} is no longer current")


def fail_task(
    connection: Connection[Any],
    lease: TaskLease,
    *,
    error: Mapping[str, object],
    retry_delay: timedelta = timedelta(seconds=30),
    retry_after: datetime | None = None,
) -> FailedTaskState:
    """Schedule a retry or terminally quarantine a task after its final attempt."""
    _validate_failure_timing(retry_delay, retry_after)
    _require_idle(connection)

    with connection.transaction():
        attempts, max_attempts = _lock_current_lease(connection, lease)
        return _transition_task_failure(
            connection,
            lease,
            attempts=attempts,
            max_attempts=max_attempts,
            error=error,
            retry_delay=retry_delay,
            retry_after=retry_after,
        )


@contextmanager
def fenced_failure(
    connection: Connection[Any],
    lease: TaskLease,
    *,
    error: Mapping[str, object],
    retry_delay: timedelta = timedelta(seconds=30),
    retry_after: datetime | None = None,
) -> Iterator[TaskLease]:
    """Atomically commit failure evidence and transition to retry or terminal state."""
    _validate_failure_timing(retry_delay, retry_after)
    _require_idle(connection)
    with connection.transaction():
        attempts, max_attempts = _lock_current_lease(connection, lease)
        yield lease
        _transition_task_failure(
            connection,
            lease,
            attempts=attempts,
            max_attempts=max_attempts,
            error=error,
            retry_delay=retry_delay,
            retry_after=retry_after,
        )


def non_terminal_task_count(connection: Connection[Any], run_id: UUID) -> int:
    """Count all unfinished work; intentionally independent of SKIP LOCKED visibility."""
    row = connection.execute(
        """
        SELECT count(*)
        FROM crawl_task
        WHERE run_id = %s
          AND state NOT IN ('done', 'failed_terminal', 'skipped_robots')
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        raise FrontierError(f"run {run_id} has no crawl tasks count")
    count = row[0]
    if not isinstance(count, int):
        raise FrontierError("database returned an invalid task count")
    return count


def _lock_current_lease(
    connection: Connection[Any],
    lease: TaskLease,
) -> tuple[int, int]:
    retailer = connection.execute(
        """
        SELECT coordinator_generation
        FROM retailer
        WHERE id = %s
        FOR SHARE
        """,
        (lease.retailer_id,),
    ).fetchone()
    if retailer is None or int(retailer[0]) != lease.coordinator_generation:
        raise LeaseLostError(f"coordinator generation for task {lease.id} is no longer current")
    run = connection.execute(
        """
        SELECT id
        FROM scrape_run
        WHERE id = %s
          AND retailer_id = %s
          AND run_date = %s
          AND status = 'running'
          AND coordinator_generation = %s
        FOR SHARE
        """,
        (
            lease.run_id,
            lease.retailer_id,
            lease.run_date,
            lease.coordinator_generation,
        ),
    ).fetchone()
    if run is None:
        raise LeaseLostError(f"run for task {lease.id} is no longer current")
    task = connection.execute(
        """
        SELECT attempts, max_attempts
        FROM crawl_task
        WHERE id = %s
          AND retailer_id = %s
          AND run_date = %s
          AND run_id = %s
          AND state = 'leased'
          AND lease_token = %s
          AND lease_expires_at > clock_timestamp()
        FOR UPDATE
        """,
        (
            lease.id,
            lease.retailer_id,
            lease.run_date,
            lease.run_id,
            lease.lease_token,
        ),
    ).fetchone()
    if task is None:
        raise LeaseLostError(f"lease for task {lease.id} is no longer current")
    return int(task[0]), int(task[1])


def _validate_failure_timing(retry_delay: timedelta, retry_after: datetime | None) -> None:
    if retry_delay < timedelta(0):
        raise ValueError("retry_delay cannot be negative")
    if retry_after is not None and (retry_after.tzinfo is None or retry_after.utcoffset() is None):
        raise ValueError("retry_after must be timezone-aware")


def _transition_task_failure(
    connection: Connection[Any],
    lease: TaskLease,
    *,
    attempts: int,
    max_attempts: int,
    error: Mapping[str, object],
    retry_delay: timedelta,
    retry_after: datetime | None,
) -> FailedTaskState:
    terminal = attempts >= max_attempts
    state: FailedTaskState = "failed_terminal" if terminal else "retry_wait"
    row = connection.execute(
        """
        UPDATE crawl_task AS task
        SET state = %s,
            next_attempt_at = CASE
                WHEN %s THEN task.next_attempt_at
                ELSE GREATEST(
                    clock_timestamp() + %s,
                    COALESCE(%s, clock_timestamp())
                )
            END,
            last_error = %s,
            lease_token = NULL,
            lease_expires_at = NULL
        FROM scrape_run AS run
        JOIN retailer AS retailer ON retailer.id = run.retailer_id
        WHERE task.id = %s
          AND task.state = 'leased'
          AND task.lease_token = %s
          AND task.lease_expires_at > clock_timestamp()
          AND run.id = task.run_id
          AND run.retailer_id = task.retailer_id
          AND run.run_date = task.run_date
          AND run.status = 'running'
          AND run.coordinator_generation = %s
          AND retailer.coordinator_generation = run.coordinator_generation
        RETURNING task.state
        """,
        (
            state,
            terminal,
            retry_delay,
            retry_after,
            Jsonb(dict(error)),
            lease.id,
            lease.lease_token,
            lease.coordinator_generation,
        ),
    ).fetchone()
    if row is None:
        raise LeaseLostError(f"lease for task {lease.id} is no longer current")
    if row[0] == "retry_wait":
        return "retry_wait"
    if row[0] == "failed_terminal":
        return "failed_terminal"
    raise FrontierError(f"database returned an invalid task state: {row[0]}")


def _require_idle(connection: Connection[Any]) -> None:
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise FrontierError("frontier operation requires an idle connection")
