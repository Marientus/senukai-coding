"""Shared, fail-closed request permits and cooldowns for an origin."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from psycopg import Connection
from psycopg.pq import TransactionStatus


class OriginLimiterError(RuntimeError):
    """Origin coordination could not be completed safely."""


class PermitLostError(OriginLimiterError):
    """The request permit is stale or expired."""


class OriginRefusedError(OriginLimiterError):
    """Fetching is blocked until an operator clears the recorded refusal."""


@dataclass(frozen=True)
class OriginPermit:
    origin: str
    slot: int
    lease_token: UUID
    lease_expires_at: datetime
    not_before: datetime


def reserve_origin(
    connection: Connection[Any],
    origin: str,
    *,
    request_delay: timedelta,
    lease_duration: timedelta = timedelta(minutes=2),
) -> OriginPermit | None:
    """Reserve the single v1 request slot and its earliest permitted start time."""
    normalized_origin = _normalize_origin(origin)
    if request_delay < timedelta(0):
        raise ValueError("request_delay cannot be negative")
    if lease_duration <= timedelta(0):
        raise ValueError("lease_duration must be positive")
    _require_idle(connection)

    with connection.transaction():
        connection.execute(
            "INSERT INTO origin_state (origin) VALUES (%s) ON CONFLICT (origin) DO NOTHING",
            (normalized_origin,),
        )
        state = connection.execute(
            """
            SELECT refusal_state, refusal_reason
            FROM origin_state
            WHERE origin = %s
            FOR UPDATE
            """,
            (normalized_origin,),
        ).fetchone()
        if state is None:
            raise OriginLimiterError("origin state disappeared during reservation")
        if state[0]:
            reason = state[1] or "no reason recorded"
            raise OriginRefusedError(f"origin {normalized_origin} is blocked: {reason}")

        current_permit = connection.execute(
            """
            SELECT lease_expires_at > clock_timestamp()
            FROM origin_permit
            WHERE origin = %s AND slot = 0
            FOR UPDATE SKIP LOCKED
            """,
            (normalized_origin,),
        ).fetchone()
        if current_permit is not None and current_permit[0]:
            return None
        if current_permit is None:
            locked_permit_exists = connection.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM origin_permit
                    WHERE origin = %s AND slot = 0
                )
                """,
                (normalized_origin,),
            ).fetchone()
            if locked_permit_exists is not None and locked_permit_exists[0]:
                return None

        start = connection.execute(
            """
            UPDATE origin_state
            SET next_request_at = GREATEST(
                next_request_at,
                clock_timestamp(),
                COALESCE(cooldown_until, '-infinity'::timestamptz)
            ) + %s
            WHERE origin = %s AND refusal_state = false
            RETURNING next_request_at - %s
            """,
            (request_delay, normalized_origin, request_delay),
        ).fetchone()
        if start is None or not isinstance(start[0], datetime):
            raise OriginLimiterError("could not reserve an origin request start")
        not_before = start[0]

        permit = connection.execute(
            """
            INSERT INTO origin_permit (origin, slot, lease_token, lease_expires_at)
            VALUES (
                %s,
                0,
                gen_random_uuid(),
                GREATEST(clock_timestamp(), %s) + %s
            )
            ON CONFLICT (origin, slot) DO UPDATE
            SET lease_token = EXCLUDED.lease_token,
                lease_expires_at = EXCLUDED.lease_expires_at
            WHERE origin_permit.lease_expires_at <= clock_timestamp()
            RETURNING lease_token, lease_expires_at
            """,
            (normalized_origin, not_before, lease_duration),
        ).fetchone()
        if permit is None:
            raise OriginLimiterError("origin permit changed during reservation")
        token, expires_at = permit
        if not isinstance(token, UUID) or not isinstance(expires_at, datetime):
            raise OriginLimiterError("database returned an invalid origin permit")

        return OriginPermit(
            origin=normalized_origin,
            slot=0,
            lease_token=token,
            lease_expires_at=expires_at,
            not_before=not_before,
        )


def heartbeat_origin_permit(
    connection: Connection[Any],
    permit: OriginPermit,
    *,
    lease_duration: timedelta = timedelta(minutes=2),
) -> datetime:
    """Extend a permit only while its current token is still live."""
    if lease_duration <= timedelta(0):
        raise ValueError("lease_duration must be positive")
    _require_idle(connection)
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE origin_permit
            SET lease_expires_at = clock_timestamp() + %s
            WHERE origin = %s
              AND slot = %s
              AND lease_token = %s
              AND lease_expires_at > clock_timestamp()
            RETURNING lease_expires_at
            """,
            (lease_duration, permit.origin, permit.slot, permit.lease_token),
        ).fetchone()
        if row is None:
            raise PermitLostError(f"permit for {permit.origin} is no longer current")
        expiry = row[0]
        if not isinstance(expiry, datetime):
            raise OriginLimiterError("database returned an invalid permit expiry")
        return expiry


def release_origin_permit(connection: Connection[Any], permit: OriginPermit) -> bool:
    """Release a slot only when the caller still owns its lease token."""
    _require_idle(connection)
    with connection.transaction():
        row = connection.execute(
            """
            DELETE FROM origin_permit
            WHERE origin = %s AND slot = %s AND lease_token = %s
            RETURNING slot
            """,
            (permit.origin, permit.slot, permit.lease_token),
        ).fetchone()
        return row is not None


def record_origin_cooldown(
    connection: Connection[Any],
    origin: str,
    until: datetime,
) -> None:
    """Persist the later cooldown deadline, never shortening an existing one."""
    normalized_origin = _normalize_origin(origin)
    _require_aware(until, "until")
    _require_idle(connection)
    with connection.transaction():
        connection.execute(
            """
            INSERT INTO origin_state (origin, cooldown_until)
            VALUES (%s, %s)
            ON CONFLICT (origin) DO UPDATE
            SET cooldown_until = GREATEST(
                COALESCE(origin_state.cooldown_until, '-infinity'::timestamptz),
                EXCLUDED.cooldown_until
            )
            """,
            (normalized_origin, until),
        )


def record_origin_refusal(
    connection: Connection[Any],
    origin: str,
    reason: str,
) -> None:
    """Block all future reservations until an operator explicitly clears the refusal."""
    normalized_origin = _normalize_origin(origin)
    if not reason.strip():
        raise ValueError("reason cannot be empty")
    _require_idle(connection)
    with connection.transaction():
        connection.execute(
            """
            INSERT INTO origin_state (origin, refusal_state, refusal_reason, refusal_at)
            VALUES (%s, true, %s, clock_timestamp())
            ON CONFLICT (origin) DO UPDATE
            SET refusal_state = true,
                refusal_reason = EXCLUDED.refusal_reason,
                refusal_at = EXCLUDED.refusal_at,
                cleared_by = NULL,
                cleared_at = NULL
            """,
            (normalized_origin, reason),
        )


def clear_origin_refusal(
    connection: Connection[Any],
    origin: str,
    *,
    cleared_by: str,
) -> bool:
    """Record an explicit operator action and allow future reservations."""
    normalized_origin = _normalize_origin(origin)
    if not cleared_by.strip():
        raise ValueError("cleared_by cannot be empty")
    _require_idle(connection)
    with connection.transaction():
        row = connection.execute(
            """
            UPDATE origin_state
            SET refusal_state = false,
                cleared_by = %s,
                cleared_at = clock_timestamp()
            WHERE origin = %s AND refusal_state = true
            RETURNING origin
            """,
            (cleared_by, normalized_origin),
        ).fetchone()
        return row is not None


def _normalize_origin(origin: str) -> str:
    parsed = urlsplit(origin)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("origin must be an HTTP(S) origin without path, query, or credentials")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _require_aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


def _require_idle(connection: Connection[Any]) -> None:
    if connection.info.transaction_status != TransactionStatus.IDLE:
        raise OriginLimiterError("origin operation requires an idle connection")
