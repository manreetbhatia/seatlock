"""The waiting room for big rushes.

Buyers take a numbered ticket and are let in at a steady rate, first come first
served, instead of all hitting the seat map at once. Redis keeps the queue. If
Redis is lost, the doors open: Postgres still prevents overselling.
"""
from datetime import UTC, datetime

import asyncpg

from app.cache import Cache
from app.errors import ApiError

_events: dict[int, asyncpg.Record] = {}  # these details never change, so remember them


async def _event(pool: asyncpg.Pool, event_id: int) -> asyncpg.Record:
    if event_id not in _events:
        row = await pool.fetchrow("SELECT queue_rate, starts_at FROM events WHERE id = $1", event_id)
        if row is None:
            raise ApiError(404, "EVENT_NOT_FOUND", "No such event")
        _events[event_id] = row
    return _events[event_id]


async def position(pool: asyncpg.Pool, cache: Cache, event_id: int, user_id: str, join: bool) -> dict:
    rate = (await _event(pool, event_id))["queue_rate"]
    room = rate and await cache.waiting_room(event_id, user_id, rate, join)
    if not room:
        return {"admitted": True, "ahead": 0, "wait_s": 0}
    ticket, admitted = room
    if ticket == 0:
        raise ApiError(404, "NOT_IN_QUEUE", "Join the queue first")
    ahead = max(0, ticket - admitted - 1)
    return {"admitted": ticket <= admitted, "ahead": ahead, "wait_s": ahead // rate}


async def require_open(pool: asyncpg.Pool, cache: Cache, event_id: int, user_id: str) -> None:
    event = await _event(pool, event_id)
    if event["starts_at"] and event["starts_at"] <= datetime.now(UTC):
        raise ApiError(409, "SHOW_STARTED", "Booking for this show has closed")
    rate = event["queue_rate"]
    room = rate and await cache.waiting_room(event_id, user_id, rate, join=False)
    if room and not 0 < room[0] <= room[1]:
        raise ApiError(403, "WAIT_IN_QUEUE", "It is not your turn yet. Please wait in the queue.")
