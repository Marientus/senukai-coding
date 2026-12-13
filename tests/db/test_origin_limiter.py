import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from bqscraper.db.origin_limiter import (
    OriginPermit,
    OriginRefusedError,
    PermitLostError,
    clear_origin_refusal,
    heartbeat_origin_permit,
    record_origin_cooldown,
    record_origin_refusal,
    release_origin_permit,
    reserve_origin,
)

pytestmark = pytest.mark.db

ORIGIN = "https://www.diy.com"


def _reserve(connection: psycopg.Connection) -> OriginPermit:
    permit = reserve_origin(
        connection,
        ORIGIN,
        request_delay=timedelta(seconds=10),
    )
    assert permit is not None
    return permit


def test_request_slots_are_spaced_by_the_configured_delay(postgres_connection) -> None:
    first = _reserve(postgres_connection)
    assert release_origin_permit(postgres_connection, first)

    second = _reserve(postgres_connection)
    assert second.not_before >= first.not_before + timedelta(seconds=10)


def test_concurrent_reservations_cannot_share_the_origin_permit(postgres_connection) -> None:
    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"],
        dbname=postgres_connection.info.dbname,
    )
    barrier = Barrier(2)

    def try_reserve() -> OriginPermit | None:
        with psycopg.connect(dsn) as connection:
            barrier.wait(timeout=5)
            return reserve_origin(
                connection,
                ORIGIN,
                request_delay=timedelta(seconds=10),
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(try_reserve)
        second = executor.submit(try_reserve)
        permits = [first.result(timeout=10), second.result(timeout=10)]

    assert sum(permit is not None for permit in permits) == 1


def test_cooldown_survives_reconnecting(postgres_connection) -> None:
    first = _reserve(postgres_connection)
    assert release_origin_permit(postgres_connection, first)
    cooldown = first.not_before + timedelta(minutes=5)
    record_origin_cooldown(postgres_connection, ORIGIN, cooldown)

    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"],
        dbname=postgres_connection.info.dbname,
    )
    with psycopg.connect(dsn) as second_connection:
        cooled = _reserve(second_connection)

    assert cooled.not_before >= cooldown


def test_refusal_blocks_reservations_until_operator_clears_it(postgres_connection) -> None:
    record_origin_refusal(postgres_connection, ORIGIN, "HTTP 503 maintenance response")

    with pytest.raises(OriginRefusedError, match="HTTP 503"):
        reserve_origin(
            postgres_connection,
            ORIGIN,
            request_delay=timedelta(seconds=10),
        )
    assert clear_origin_refusal(postgres_connection, ORIGIN, cleared_by="operator")
    assert _reserve(postgres_connection).origin == ORIGIN


def test_expired_permit_can_be_reclaimed_and_heartbeat_is_fenced(postgres_connection) -> None:
    first = _reserve(postgres_connection)
    assert (
        heartbeat_origin_permit(
            postgres_connection,
            first,
            lease_duration=timedelta(minutes=3),
        )
        > first.lease_expires_at
    )

    postgres_connection.execute(
        """
        UPDATE origin_permit
        SET lease_expires_at = clock_timestamp() - interval '1 second'
        WHERE origin = %s AND slot = %s
        """,
        (first.origin, first.slot),
    )
    postgres_connection.commit()
    reclaimed = _reserve(postgres_connection)

    assert reclaimed.lease_token != first.lease_token
    with pytest.raises(PermitLostError):
        heartbeat_origin_permit(postgres_connection, first)


def test_releasing_permit_requires_current_token(postgres_connection) -> None:
    permit = _reserve(postgres_connection)

    assert release_origin_permit(postgres_connection, permit)
    assert not release_origin_permit(postgres_connection, permit)


def test_missing_coordination_table_raises_without_fallback(postgres_connection) -> None:
    postgres_connection.execute("DROP TABLE origin_state CASCADE")
    postgres_connection.commit()

    with pytest.raises(psycopg.errors.UndefinedTable):
        reserve_origin(
            postgres_connection,
            ORIGIN,
            request_delay=timedelta(seconds=10),
        )
