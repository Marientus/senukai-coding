import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from bqscraper.db.frontier import (
    LeaseLostError,
    NewTask,
    TaskLease,
    claim_tasks,
    enqueue_tasks,
    fail_task,
    fenced_completion,
    heartbeat_task,
    non_terminal_task_count,
)

pytestmark = pytest.mark.db


def _seed_run(connection: psycopg.Connection) -> tuple[UUID, UUID, UUID, date]:
    retailer_id = uuid4()
    run_id = uuid4()
    product_id = uuid4()
    run_date = date(2026, 12, 12)
    connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, %s, %s, %s)",
        (retailer_id, "bq", "B&Q UK", "https://www.diy.com"),
    )
    connection.execute(
        """
        INSERT INTO scrape_run
            (id, retailer_id, run_date, kind, coordinator_generation, config_hash, scope_hash)
        VALUES (%s, %s, %s, 'manual', 0, %s, %s)
        """,
        (run_id, retailer_id, run_date, "a" * 64, "b" * 64),
    )
    connection.execute(
        "INSERT INTO product (id, retailer_id, retailer_product_id) VALUES (%s, %s, %s)",
        (product_id, retailer_id, "12345"),
    )
    connection.commit()
    return retailer_id, run_id, product_id, run_date


def _new_task(
    retailer_id: UUID,
    run_id: UUID,
    run_date: date,
    *,
    canonical_key: str = "product:12345",
    max_attempts: int = 3,
) -> NewTask:
    return NewTask(
        retailer_id=retailer_id,
        run_date=run_date,
        run_id=run_id,
        stage="product",
        canonical_key=canonical_key,
        url="https://www.diy.com/departments/widget/12345_BQ.prd",
        original_url="https://www.diy.com/departments/widget/12345_BQ.prd",
        max_attempts=max_attempts,
    )


def test_enqueue_deduplicates_and_counts_non_terminal_tasks(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    task = _new_task(retailer_id, run_id, run_date)

    assert enqueue_tasks(postgres_connection, (task, task)) == 1
    assert non_terminal_task_count(postgres_connection, run_id) == 1


def test_claim_skips_locked_task_and_increments_attempts(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    task = _new_task(retailer_id, run_id, run_date)
    assert enqueue_tasks(postgres_connection, (task,)) == 1

    second_dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"],
        dbname=postgres_connection.info.dbname,
    )
    with psycopg.connect(second_dsn) as second_connection:
        with postgres_connection.transaction():
            task_id = postgres_connection.execute(
                "SELECT id FROM crawl_task WHERE run_id = %s FOR UPDATE",
                (run_id,),
            ).fetchone()[0]
            assert claim_tasks(second_connection, run_id=run_id) == ()

        claimed = claim_tasks(second_connection, run_id=run_id)

    assert len(claimed) == 1
    assert claimed[0].id == task_id
    assert claimed[0].attempts == 1
    assert claimed[0].coordinator_generation == 0


def test_stage_filter_leaves_other_stage_leases_untouched(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    product_task = _new_task(retailer_id, run_id, run_date)
    robots_task = NewTask(
        retailer_id=retailer_id,
        run_date=run_date,
        run_id=run_id,
        stage="robots",
        canonical_key="https://www.diy.com/robots.txt",
        url="https://www.diy.com/robots.txt",
        original_url="https://www.diy.com/robots.txt",
    )
    assert enqueue_tasks(postgres_connection, (product_task, robots_task)) == 2
    robots_id = postgres_connection.execute(
        "SELECT id FROM crawl_task WHERE run_id = %s AND stage = 'robots'",
        (run_id,),
    ).fetchone()[0]
    postgres_connection.execute(
        """
        UPDATE crawl_task
        SET state = 'leased',
            attempts = max_attempts,
            lease_token = gen_random_uuid(),
            lease_expires_at = clock_timestamp() - interval '1 second'
        WHERE id = %s
        """,
        (robots_id,),
    )
    postgres_connection.commit()

    claimed = claim_tasks(postgres_connection, run_id=run_id, stages=("product",))

    assert len(claimed) == 1
    assert claimed[0].stage == "product"
    robot_state = postgres_connection.execute(
        "SELECT state FROM crawl_task WHERE id = %s", (robots_id,)
    ).fetchone()[0]
    assert robot_state == "leased"


def test_distinct_completions_for_one_run_can_progress_concurrently(postgres_connection) -> None:
    retailer_id, run_id, first_product_id, run_date = _seed_run(postgres_connection)
    second_product_id = uuid4()
    postgres_connection.execute(
        "INSERT INTO product (id, retailer_id, retailer_product_id) VALUES (%s, %s, %s)",
        (second_product_id, retailer_id, "67890"),
    )
    postgres_connection.commit()
    enqueue_tasks(
        postgres_connection,
        (
            _new_task(retailer_id, run_id, run_date, canonical_key="product:12345"),
            _new_task(retailer_id, run_id, run_date, canonical_key="product:67890"),
        ),
    )
    leases = claim_tasks(postgres_connection, run_id=run_id, limit=2)
    assert len(leases) == 2
    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"],
        dbname=postgres_connection.info.dbname,
    )
    barrier = Barrier(2)

    def write_completion(lease: TaskLease, product_id: UUID) -> None:
        with psycopg.connect(dsn) as connection, fenced_completion(connection, lease):
            barrier.wait(timeout=5)
            connection.execute(
                """
                INSERT INTO run_product
                    (retailer_id, run_date, run_id, product_id, outcome)
                VALUES (%s, %s, %s, %s, 'ok')
                """,
                (retailer_id, run_date, run_id, product_id),
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(write_completion, leases[0], first_product_id)
        second = executor.submit(write_completion, leases[1], second_product_id)
        first.result(timeout=10)
        second.result(timeout=10)

    assert non_terminal_task_count(postgres_connection, run_id) == 0


def test_heartbeat_extends_lease_and_expired_lease_can_be_reclaimed(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    enqueue_tasks(postgres_connection, (_new_task(retailer_id, run_id, run_date),))
    first_lease = claim_tasks(postgres_connection, run_id=run_id)[0]

    extended_expiry = heartbeat_task(
        postgres_connection,
        first_lease,
        lease_duration=timedelta(minutes=3),
    )
    assert extended_expiry > first_lease.lease_expires_at

    postgres_connection.execute(
        "UPDATE crawl_task SET lease_expires_at = clock_timestamp() - interval '1 second' "
        "WHERE id = %s",
        (first_lease.id,),
    )
    postgres_connection.commit()
    reclaimed = claim_tasks(postgres_connection, run_id=run_id)[0]

    assert reclaimed.id == first_lease.id
    assert reclaimed.attempts == 2
    assert reclaimed.lease_token != first_lease.lease_token


def test_stale_token_cannot_write_completion(postgres_connection) -> None:
    retailer_id, run_id, product_id, run_date = _seed_run(postgres_connection)
    enqueue_tasks(postgres_connection, (_new_task(retailer_id, run_id, run_date),))
    lease = claim_tasks(postgres_connection, run_id=run_id)[0]
    stale_lease = replace(lease, lease_token=uuid4())

    with pytest.raises(LeaseLostError), fenced_completion(postgres_connection, stale_lease):
        postgres_connection.execute(
            """
            INSERT INTO run_product (retailer_id, run_date, run_id, product_id, outcome)
            VALUES (%s, %s, %s, %s, 'ok')
            """,
            (retailer_id, lease.run_date, run_id, product_id),
        )

    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM run_product WHERE run_id = %s",
            (run_id,),
        ).fetchone()[0]
        == 0
    )


def test_completion_rolls_back_if_run_is_no_longer_running(postgres_connection) -> None:
    retailer_id, run_id, product_id, run_date = _seed_run(postgres_connection)
    enqueue_tasks(postgres_connection, (_new_task(retailer_id, run_id, run_date),))
    lease = claim_tasks(postgres_connection, run_id=run_id)[0]

    with pytest.raises(LeaseLostError), fenced_completion(postgres_connection, lease):
        postgres_connection.execute(
            """
            INSERT INTO run_product (retailer_id, run_date, run_id, product_id, outcome)
            VALUES (%s, %s, %s, %s, 'ok')
            """,
            (retailer_id, lease.run_date, run_id, product_id),
        )
        postgres_connection.execute(
            "UPDATE scrape_run SET status = 'collected' WHERE id = %s",
            (run_id,),
        )

    assert (
        postgres_connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s", (run_id,)
        ).fetchone()[0]
        == "running"
    )
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM run_product WHERE run_id = %s",
            (run_id,),
        ).fetchone()[0]
        == 0
    )


def test_completion_rolls_back_if_lease_expires_during_writes(postgres_connection) -> None:
    retailer_id, run_id, product_id, run_date = _seed_run(postgres_connection)
    enqueue_tasks(postgres_connection, (_new_task(retailer_id, run_id, run_date),))
    lease = claim_tasks(postgres_connection, run_id=run_id)[0]

    with pytest.raises(LeaseLostError), fenced_completion(postgres_connection, lease):
        postgres_connection.execute(
            """
            INSERT INTO run_product (retailer_id, run_date, run_id, product_id, outcome)
            VALUES (%s, %s, %s, %s, 'ok')
            """,
            (retailer_id, lease.run_date, run_id, product_id),
        )
        postgres_connection.execute(
            """
            UPDATE crawl_task
            SET lease_expires_at = clock_timestamp() - interval '1 second'
            WHERE id = %s
            """,
            (lease.id,),
        )

    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM run_product WHERE run_id = %s",
            (run_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        postgres_connection.execute(
            "SELECT state FROM crawl_task WHERE id = %s", (lease.id,)
        ).fetchone()[0]
        == "leased"
    )


def test_expired_last_attempt_is_terminalized(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    task = _new_task(retailer_id, run_id, run_date, max_attempts=1)
    enqueue_tasks(postgres_connection, (task,))
    lease = claim_tasks(postgres_connection, run_id=run_id)[0]
    postgres_connection.execute(
        """
        UPDATE crawl_task
        SET lease_expires_at = clock_timestamp() - interval '1 second'
        WHERE id = %s
        """,
        (lease.id,),
    )
    postgres_connection.commit()

    assert claim_tasks(postgres_connection, run_id=run_id) == ()
    assert (
        postgres_connection.execute(
            "SELECT state FROM crawl_task WHERE id = %s", (lease.id,)
        ).fetchone()[0]
        == "failed_terminal"
    )
    assert non_terminal_task_count(postgres_connection, run_id) == 0


def test_third_failed_attempt_becomes_terminal(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    enqueue_tasks(postgres_connection, (_new_task(retailer_id, run_id, run_date),))

    for expected_attempt in range(1, 4):
        lease = claim_tasks(postgres_connection, run_id=run_id)[0]
        assert lease.attempts == expected_attempt
        outcome = fail_task(
            postgres_connection,
            lease,
            error={"reason": "temporary failure"},
            retry_delay=timedelta(0),
        )
        assert outcome == ("retry_wait" if expected_attempt < 3 else "failed_terminal")

    assert non_terminal_task_count(postgres_connection, run_id) == 0


def test_retry_after_is_a_minimum_delay(postgres_connection) -> None:
    retailer_id, run_id, _, run_date = _seed_run(postgres_connection)
    enqueue_tasks(postgres_connection, (_new_task(retailer_id, run_id, run_date),))
    lease = claim_tasks(postgres_connection, run_id=run_id)[0]
    retry_after = datetime.now(UTC) + timedelta(minutes=5)

    assert (
        fail_task(
            postgres_connection,
            lease,
            error={"reason": "rate limited"},
            retry_delay=timedelta(seconds=1),
            retry_after=retry_after,
        )
        == "retry_wait"
    )
    assert claim_tasks(postgres_connection, run_id=run_id) == ()
