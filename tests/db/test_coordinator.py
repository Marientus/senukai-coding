from __future__ import annotations

import os
from datetime import date
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from bqscraper.coordinator import (
    CategorySeed,
    CollectionNotReadyError,
    Coordinator,
    CoordinatorBusyError,
    RunConfigMismatchError,
    RunSpec,
)
from bqscraper.db.frontier import LeaseLostError, claim_tasks, fenced_completion

pytestmark = pytest.mark.db

_CATEGORY_URL = "https://www.diy.com/category/widgets.cat"


def _retailer(connection: psycopg.Connection) -> UUID:
    retailer_id = uuid4()
    connection.execute(
        "INSERT INTO retailer (id, code, name, base_url) VALUES (%s, 'bq', 'B&Q UK', %s)",
        (retailer_id, "https://www.diy.com"),
    )
    connection.commit()
    return retailer_id


def _spec(retailer_id: UUID, *, parser_version: str = "parser-v1") -> RunSpec:
    return RunSpec(
        retailer_id=retailer_id,
        run_date=date(2026, 12, 12),
        kind="manual",
        categories=(CategorySeed(_CATEGORY_URL, "Widgets"),),
        scope={"country": "UK"},
        context_key="default",
        parser_version=parser_version,
        offer_policy_version=1,
        hash_schema_version=1,
        robots_hash="c" * 64,
    )


def _second_connection(connection: psycopg.Connection) -> psycopg.Connection:
    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"],
        dbname=connection.info.dbname,
    )
    return psycopg.connect(dsn)


def test_second_coordinator_cannot_acquire_the_retailer_lock(postgres_connection) -> None:
    retailer_id = _retailer(postgres_connection)
    with _second_connection(postgres_connection) as other_connection:
        with Coordinator(postgres_connection, retailer_id), pytest.raises(CoordinatorBusyError):
            Coordinator(other_connection, retailer_id).acquire()

        with Coordinator(other_connection, retailer_id) as coordinator:
            assert coordinator.generation == 2


def test_resume_reuses_run_and_seeding_is_idempotent(postgres_connection) -> None:
    retailer_id = _retailer(postgres_connection)
    spec = _spec(retailer_id)

    with Coordinator(postgres_connection, retailer_id) as first:
        original = first.create_or_resume(spec)
    with Coordinator(postgres_connection, retailer_id) as second:
        resumed = second.create_or_resume(spec)

    assert resumed.run_id == original.run_id
    assert resumed.resumed is True
    assert resumed.coordinator_generation == 2
    assert (
        postgres_connection.execute(
            "SELECT count(*) FROM crawl_task WHERE run_id = %s",
            (original.run_id,),
        ).fetchone()[0]
        == 1
    )
    assert (
        postgres_connection.execute(
            "SELECT coordinator_generation FROM scrape_run WHERE id = %s",
            (original.run_id,),
        ).fetchone()[0]
        == 2
    )


def test_config_mismatch_requires_explicit_abort(postgres_connection) -> None:
    retailer_id = _retailer(postgres_connection)
    original_spec = _spec(retailer_id)
    with Coordinator(postgres_connection, retailer_id) as first:
        original = first.create_or_resume(original_spec)

    with Coordinator(postgres_connection, retailer_id) as coordinator:
        with pytest.raises(RunConfigMismatchError) as error:
            coordinator.create_or_resume(_spec(retailer_id, parser_version="parser-v2"))
        assert error.value.run_id == original.run_id
        assert coordinator.abort_run(original.run_id, reason="parser configuration changed")
        replacement = coordinator.create_or_resume(_spec(retailer_id, parser_version="parser-v2"))

    assert replacement.run_id != original.run_id
    assert postgres_connection.execute(
        "SELECT status, abort_reason FROM scrape_run WHERE id = %s",
        (original.run_id,),
    ).fetchone() == ("aborted", "parser configuration changed")


def test_old_generation_cannot_write_after_resume(postgres_connection) -> None:
    retailer_id = _retailer(postgres_connection)
    spec = _spec(retailer_id)
    with Coordinator(postgres_connection, retailer_id) as first:
        run = first.create_or_resume(spec)
    lease = claim_tasks(postgres_connection, run_id=run.run_id)[0]

    with (
        _second_connection(postgres_connection) as other_connection,
        Coordinator(other_connection, retailer_id) as second,
    ):
        resumed = second.create_or_resume(spec)
        assert resumed.run_id == run.run_id

    with pytest.raises(LeaseLostError), fenced_completion(postgres_connection, lease):
        postgres_connection.execute(
            "UPDATE run_category_coverage SET pages = pages + 1 WHERE run_id = %s",
            (run.run_id,),
        )

    assert (
        postgres_connection.execute(
            "SELECT pages FROM run_category_coverage WHERE run_id = %s",
            (run.run_id,),
        ).fetchone()[0]
        == 0
    )


def test_collection_requires_closed_discovery_and_terminal_tasks(postgres_connection) -> None:
    retailer_id = _retailer(postgres_connection)
    with Coordinator(postgres_connection, retailer_id) as coordinator:
        run = coordinator.create_or_resume(_spec(retailer_id))
        with pytest.raises(CollectionNotReadyError):
            coordinator.collect(run.run_id)

        postgres_connection.execute(
            "UPDATE crawl_task SET state = 'done' WHERE run_id = %s",
            (run.run_id,),
        )
        postgres_connection.execute(
            "UPDATE run_category_coverage SET discovery_complete = true WHERE run_id = %s",
            (run.run_id,),
        )
        postgres_connection.commit()
        coordinator.collect(run.run_id)

    assert (
        postgres_connection.execute(
            "SELECT status FROM scrape_run WHERE id = %s", (run.run_id,)
        ).fetchone()[0]
        == "collected"
    )
