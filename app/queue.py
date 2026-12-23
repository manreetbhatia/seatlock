"""The waiting room for big rushes.

Buyers take a numbered ticket and are let in at a steady rate, first come first
served, instead of all hitting the seat map at once. Redis keeps the queue. If
Redis is lost, the doors open: Postgres still prevents overselling.
"""
import asyncpg

from app.cache import Cache
from app.errors import ApiError

_queue_rates: dict[int, int | None] = {}  # an event's rate never changes, so remember it


async def queue_rate(pool: asyncpg.Pool, event_id: int) -> int | None:
    if event_id not in _queue_rates:
        row = await pool.fetchrow("SELECT queue_rate FROM events WHERE id = $1", event_id)
        if row is None:
            raise ApiError(404, "EVENT_NOT_FOUND", "No such event")
        _queue_rates[event_id] = row["queue_rate"]
    return _queue_rates[event_id]


async def position(pool: asyncpg.Pool, cache: Cache, event_id: int, user_id: str, join: bool) -> dict:
    rate = await queue_rate(pool, event_id)
    room = rate and await cache.waiting_room(event_id, user_id, rate, join)
    if not room:
        return {"admitted": True, "ahead": 0, "wait_s": 0}
    ticket, admitted = room
    if ticket == 0:
        raise ApiError(404, "NOT_IN_QUEUE", "Join the queue first")
    ahead = max(0, ticket - admitted - 1)
    return {"admitted": ticket <= admitted, "ahead": ahead, "wait_s": ahead // rate}


async def require_admission(pool: asyncpg.Pool, cache: Cache, event_id: int, user_id: str) -> None:
    rate = await queue_rate(pool, event_id)
    room = rate and await cache.waiting_room(event_id, user_id, rate, join=False)
    if room and not 0 < room[0] <= room[1]:
        raise ApiError(403, "WAIT_IN_QUEUE", "It is not your turn yet. Please wait in the queue.")
