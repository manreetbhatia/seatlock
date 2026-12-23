"""Putting a temporary hold on one or more seats, and giving them back.

A group is all or nothing: four friends never end up with three seats.
"""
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
           hold_expires_at = $4::timestamptz + make_interval(secs => $5)
     WHERE id = ANY($1::bigint[])
 RETURNING id, label, tier, price_paise, hold_expires_at
"""
FREE_SEAT = """UPDATE seats SET status = 'AVAILABLE', hold_id = NULL, held_by = NULL, hold_expires_at = NULL"""


async def _check_seat_limit(conn: asyncpg.Connection, event_id: int, user_id: str, wanted: int) -> None:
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
    if count + wanted > settings.max_seats_per_user:
        raise ApiError(409, "SEAT_LIMIT", f"You can have at most {settings.max_seats_per_user} seats for one show")


async def _grant(conn: asyncpg.Connection, seat_ids: list[int], hold_id: UUID, user_id: str) -> dict:
    now = await conn.fetchval("SELECT clock_timestamp()")  # one expiry time for the whole group
    rows = await conn.fetch(GRANT_HOLD, seat_ids, hold_id, user_id, now, float(settings.hold_ttl_s))
    seats = [{"seat_id": r["id"], "seat": r["label"], "tier": r["tier"], "price_paise": r["price_paise"]}
             for r in sorted(rows, key=lambda r: r["id"])]
    return {"hold_id": hold_id, "seats": seats, "total_paise": sum(s["price_paise"] for s in seats),
            "expires_at": rows[0]["hold_expires_at"], "seconds_left": settings.hold_ttl_s}


async def hold_seats(pool: asyncpg.Pool, cache: Cache, event_id: int, seat_ids: list[int], user_id: str) -> dict:
    """Hold exactly these seats, or none of them."""
    seat_ids = sorted(set(seat_ids))
    hold_id = uuid4()

    # Gate 1, Redis: take every seat's key at once. For popular seats almost
    # everyone stops here, without using a database connection.
    if not await cache.try_hold(seat_ids, hold_id, settings.hold_ttl_s):
        raise ApiError(409, "SEAT_HELD", "Sorry, someone else just picked one of those seats")

    # Gate 2, Postgres: the row locks make check-then-update atomic.
    try:
        async with pool.acquire() as conn, conn.transaction():
            await _check_seat_limit(conn, event_id, user_id, len(seat_ids))
            # ORDER BY matters: if everyone locks seats in the same order, two
            # overlapping groups (A1+A2 and A2+A1) wait in line instead of deadlocking.
            rows = await conn.fetch(
                """SELECT status, status = 'HELD' AND hold_expires_at > clock_timestamp() AS held
                     FROM seats WHERE id = ANY($1::bigint[]) AND event_id = $2 ORDER BY id FOR UPDATE""",
                seat_ids, event_id,
            )
            if len(rows) != len(seat_ids):
                raise ApiError(404, "SEAT_NOT_FOUND", "No such seat for this show")
            if any(row["status"] == "BOOKED" for row in rows):
                raise ApiError(409, "SEAT_BOOKED", "Sorry, one of those seats is already sold")
            if any(row["held"] for row in rows):
                raise ApiError(409, "SEAT_HELD", "Sorry, someone else just picked one of those seats")
            hold = await _grant(conn, seat_ids, hold_id, user_id)
    except BaseException:
        await cache.drop_hold(seat_ids, hold_id)  # only removes our own keys
        raise
    await cache.publish(event_id, seat_ids, "HELD")
    return hold


async def hold_best_seats(pool: asyncpg.Pool, cache: Cache, event_id: int, count: int, user_id: str) -> dict:
    """Hold the first free seats, whichever they are."""
    if await cache.is_sold_out(event_id):
        raise ApiError(409, "SOLD_OUT", "No seats available")

    hold_id, hold = uuid4(), None
    async with pool.acquire() as conn, conn.transaction():
        await _check_seat_limit(conn, event_id, user_id, count)
        # SKIP LOCKED: instead of queueing behind another buyer for the same
        # row, step over it and take the next free seat.
        rows = await conn.fetch(
            """SELECT id FROM seats
                WHERE event_id = $1
                  AND (status = 'AVAILABLE' OR (status = 'HELD' AND hold_expires_at <= clock_timestamp()))
                ORDER BY id LIMIT $2 FOR UPDATE SKIP LOCKED""",
            event_id, count,
        )
        seat_ids = [row["id"] for row in rows]
        if len(seat_ids) == count:
            hold = await _grant(conn, seat_ids, hold_id, user_id)

    if hold is None:
        if seat_ids:
            raise ApiError(409, "NOT_ENOUGH_SEATS", "There are not that many seats left together. Try fewer.")
        await cache.mark_sold_out(event_id)
        raise ApiError(409, "SOLD_OUT", "No seats available")
    await cache.record_hold(seat_ids, hold_id, settings.hold_ttl_s)
    await cache.publish(event_id, seat_ids, "HELD")
    return hold


async def release_hold(pool: asyncpg.Pool, cache: Cache, hold_id: UUID, user_id: str) -> None:
    """The buyer changed their mind."""
    async with pool.acquire() as conn, conn.transaction():
        rows = await conn.fetch(
            """SELECT id, event_id FROM seats WHERE hold_id = $1 AND held_by = $2 AND status = 'HELD'
                ORDER BY id FOR UPDATE""",
            hold_id, user_id,
        )
        if not rows:
            raise ApiError(404, "HOLD_NOT_FOUND", "No such active hold")
        if await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM orders WHERE hold_id = $1 AND status = 'PENDING')", hold_id
        ):
            raise ApiError(409, "PAYMENT_IN_PROGRESS", "This hold is being paid for")
        seat_ids = [row["id"] for row in rows]
        await conn.execute(f"{FREE_SEAT} WHERE id = ANY($1::bigint[])", seat_ids)
    await cache.drop_hold(seat_ids, hold_id)
    await cache.seats_freed(rows[0]["event_id"], seat_ids)


async def release_expired(pool: asyncpg.Pool, cache: Cache, batch: int = 500) -> int:
    """Put seats with expired holds back on sale. Safe to run from many workers."""
    rows = await pool.fetch(
        f"""WITH expired AS (
               SELECT id, event_id, hold_id FROM seats
                WHERE status = 'HELD' AND hold_expires_at <= clock_timestamp()
                ORDER BY hold_expires_at LIMIT $1 FOR UPDATE SKIP LOCKED),
            freed AS ({FREE_SEAT} WHERE id IN (SELECT id FROM expired))
           SELECT * FROM expired""",
        batch,
    )
    by_event: dict[int, list[int]] = {}
    for row in rows:
        await cache.drop_hold([row["id"]], row["hold_id"])
        by_event.setdefault(row["event_id"], []).append(row["id"])
    for event_id, seat_ids in by_event.items():
        await cache.seats_freed(event_id, seat_ids)
    return len(rows)
