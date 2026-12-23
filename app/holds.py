"""Putting a temporary hold on a seat, and giving it back."""
from uuid import UUID, uuid4

import asyncpg

from app.cache import Cache
from app.config import settings
from app.errors import ApiError

# clock_timestamp() rather than now(): now() is frozen at the start of the
# transaction, which may have spent a while waiting for the row lock.
GRANT_HOLD = """
    UPDATE seats
       SET status = 'HELD', hold_id = $2, held_by = $3,
           hold_expires_at = clock_timestamp() + make_interval(secs => $4)
     WHERE id = $1
 RETURNING id, event_id, label, price_paise, hold_id, hold_expires_at
"""


async def _check_seat_limit(conn: asyncpg.Connection, event_id: int, user_id: str) -> None:
    """One person cannot grab the whole hall.

    "Count, then hold" is a race too: ten parallel requests could all count zero.
    The advisory lock makes one user's requests for one event take turns, without
    slowing down anyone else.
    """
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"{event_id}:{user_id}")
    count = await conn.fetchval(
        """SELECT count(*) FROM seats
            WHERE event_id = $1 AND held_by = $2
              AND (status = 'BOOKED' OR (status = 'HELD' AND hold_expires_at > clock_timestamp()))""",
        event_id, user_id,
    )
    if count >= settings.max_seats_per_user:
        raise ApiError(409, "SEAT_LIMIT", f"You can have at most {settings.max_seats_per_user} seats for this event")


async def hold_seat(pool: asyncpg.Pool, cache: Cache, event_id: int, seat_id: int, user_id: str) -> asyncpg.Record:
    """Hold one specific seat."""
    hold_id = uuid4()

    # Gate 1, Redis: SET NX EX. For a popular seat almost everyone stops here,
    # without using a database connection.
    if not await cache.try_hold(seat_id, hold_id, settings.hold_ttl_s):
        raise ApiError(409, "SEAT_HELD", "Seat temporarily held by someone else")

    # Gate 2, Postgres: the row lock makes check-then-update atomic.
    try:
        async with pool.acquire() as conn, conn.transaction():
            await _check_seat_limit(conn, event_id, user_id)
            seat = await conn.fetchrow(
                """SELECT status, status = 'HELD' AND hold_expires_at > clock_timestamp() AS held
                     FROM seats WHERE id = $1 AND event_id = $2 FOR UPDATE""",
                seat_id, event_id,
            )
            if seat is None:
                raise ApiError(404, "SEAT_NOT_FOUND", "No such seat for this event")
            if seat["status"] == "BOOKED":
                raise ApiError(409, "SEAT_BOOKED", "Seat already sold")
            if seat["held"]:
                raise ApiError(409, "SEAT_HELD", "Seat temporarily held by someone else")
            hold = await conn.fetchrow(GRANT_HOLD, seat_id, hold_id, user_id, float(settings.hold_ttl_s))
    except BaseException:
        await cache.drop_hold(seat_id, hold_id)  # only removes our own key
        raise
    return hold


async def hold_any_seat(pool: asyncpg.Pool, cache: Cache, event_id: int, user_id: str) -> asyncpg.Record:
    """Hold the first free seat."""
    if await cache.is_sold_out(event_id):
        raise ApiError(409, "SOLD_OUT", "No seats available")

    hold_id = uuid4()
    async with pool.acquire() as conn, conn.transaction():
        await _check_seat_limit(conn, event_id, user_id)
        # SKIP LOCKED: instead of queueing behind another buyer for the same
        # row, step over it and take the next free seat.
        seat_id = await conn.fetchval(
            """SELECT id FROM seats
                WHERE event_id = $1
                  AND (status = 'AVAILABLE' OR (status = 'HELD' AND hold_expires_at <= clock_timestamp()))
                ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED""",
            event_id,
        )
        hold = seat_id and await conn.fetchrow(
            GRANT_HOLD, seat_id, hold_id, user_id, float(settings.hold_ttl_s)
        )
        if hold is None and not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM events WHERE id = $1)", event_id):
            raise ApiError(404, "EVENT_NOT_FOUND", "No such event")

    if hold is None:
        await cache.mark_sold_out(event_id)
        raise ApiError(409, "SOLD_OUT", "No seats available")
    await cache.record_hold(hold["id"], hold_id, settings.hold_ttl_s)
    return hold


async def release_hold(pool: asyncpg.Pool, cache: Cache, hold_id: UUID, user_id: str) -> None:
    """The buyer changed their mind."""
    async with pool.acquire() as conn, conn.transaction():
        seat = await conn.fetchrow(
            "SELECT id, event_id FROM seats WHERE hold_id = $1 AND held_by = $2 AND status = 'HELD' FOR UPDATE",
            hold_id, user_id,
        )
        if seat is None:
            raise ApiError(404, "HOLD_NOT_FOUND", "No such active hold")
        if await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM orders WHERE hold_id = $1 AND status = 'PENDING')", hold_id
        ):
            raise ApiError(409, "PAYMENT_IN_PROGRESS", "This hold is being paid for")
        await conn.execute(
            """UPDATE seats SET status = 'AVAILABLE', hold_id = NULL, held_by = NULL, hold_expires_at = NULL
                WHERE id = $1""",
            seat["id"],
        )
    await cache.drop_hold(seat["id"], hold_id)
    await cache.seats_changed(seat["event_id"])


async def release_expired(pool: asyncpg.Pool, cache: Cache, batch: int = 500) -> int:
    """Put seats with expired holds back on sale. Safe to run from many workers."""
    rows = await pool.fetch(
        """WITH expired AS (
               SELECT id, event_id, hold_id FROM seats
                WHERE status = 'HELD' AND hold_expires_at <= clock_timestamp()
                ORDER BY hold_expires_at LIMIT $1 FOR UPDATE SKIP LOCKED)
           UPDATE seats s
              SET status = 'AVAILABLE', hold_id = NULL, held_by = NULL, hold_expires_at = NULL
             FROM expired e WHERE s.id = e.id
        RETURNING e.id, e.event_id, e.hold_id""",
        batch,
    )
    for row in rows:
        await cache.drop_hold(row["id"], row["hold_id"])
    for event_id in {row["event_id"] for row in rows}:
        await cache.seats_changed(event_id)
    return len(rows)
