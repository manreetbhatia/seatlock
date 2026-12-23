"""Everything we do with Redis.

Redis is a fast gate in front of Postgres, never the source of truth. Every key
has a TTL, so stale data heals itself, and if Redis is down each method returns
"don't know" and the request falls through to Postgres.
"""
import json
import logging
import time
from uuid import UUID

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from app.config import settings

log = logging.getLogger(__name__)

# Take the keys of a whole group, or none of them. For one seat this is exactly
# SET key value NX EX; the script extends that to several keys in one atomic step.
TAKE_ALL = """
for _, key in ipairs(KEYS) do
  if redis.call('EXISTS', key) == 1 then return 0 end
end
for _, key in ipairs(KEYS) do redis.call('SET', key, ARGV[1], 'EX', ARGV[2]) end
return 1
"""
# Delete or extend a hold only if it is still ours. A plain GET then DEL could
# delete a hold that someone else took in between; a Lua script runs atomically.
DELETE_IF_MINE = """
for _, key in ipairs(KEYS) do
  if redis.call('GET', key) == ARGV[1] then redis.call('DEL', key) end
end
"""
EXTEND_IF_MINE = """
for _, key in ipairs(KEYS) do
  if redis.call('GET', key) == ARGV[1] then redis.call('EXPIRE', key, ARGV[2]) end
end
"""

# Token bucket: a bucket holds up to `burst` tokens and refills at `rate` per
# second. Each request takes one. Returns 0 if allowed, else seconds to wait.
TOKEN_BUCKET = """
local rate, burst = tonumber(ARGV[1]), tonumber(ARGV[2])
local t = redis.call('TIME')
local now = t[1] + t[2] / 1000000
local saved = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = math.min(burst, (tonumber(saved[1]) or burst) + (now - (tonumber(saved[2]) or now)) * rate)
local wait = 0
if tokens >= 1 then tokens = tokens - 1 else wait = math.ceil((1 - tokens) / rate) end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'at', string.format('%.6f', now))
redis.call('EXPIRE', KEYS[1], math.ceil(burst / rate) + 1)
return wait
"""

# Waiting room. KEYS: state hash (last ticket, admitted, at), tickets hash (user -> number).
# ARGV: user, buyers per second, 1 to join or 0 to only look.
# Returns {ticket number or 0, highest number admitted so far}.
#
# The door opens as time passes, worked out whenever someone asks, so it needs no
# background job. It never admits past the last ticket, so quiet minutes do not
# build up into a flood later.
WAITING_ROOM = """
local rate = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = t[1] + t[2] / 1000000
local s = redis.call('HMGET', KEYS[1], 'last', 'admitted', 'at')
local last, admitted, at = tonumber(s[1]) or 0, tonumber(s[2]) or 0, tonumber(s[3]) or now
local let_in = math.floor((now - at) * rate)
if admitted >= last then
  at = now
elseif let_in > 0 then
  admitted = math.min(last, admitted + let_in)
  at = at + let_in / rate
end
local ticket = tonumber(redis.call('HGET', KEYS[2], ARGV[1])) or 0
if ticket == 0 and ARGV[3] == '1' then
  last = last + 1
  ticket = last
  redis.call('HSET', KEYS[2], ARGV[1], ticket)
end
redis.call('HSET', KEYS[1], 'last', last, 'admitted', admitted, 'at', string.format('%.6f', at))
redis.call('EXPIRE', KEYS[1], 86400)
redis.call('EXPIRE', KEYS[2], 86400)
return {ticket, admitted}
"""

SOLD_OUT_TTL_S = 2
AVAILABILITY_TTL_S = 1
VIEWER_TTL_S = 15


def _hold_keys(seat_ids: list[int]) -> list[str]:
    return [f"hold:seat:{seat_id}" for seat_id in seat_ids]


class Cache:
    def __init__(self) -> None:
        self.redis = Redis(
            connection_pool=BlockingConnectionPool.from_url(
                settings.redis_url, max_connections=settings.redis_pool_size, timeout=5,
                socket_connect_timeout=1, socket_timeout=2, decode_responses=True,
            )
        )

    async def close(self) -> None:
        await self.redis.aclose()

    async def _run(self, command):
        try:
            return await command
        except (RedisError, OSError) as exc:
            log.warning("Redis unavailable, falling back to Postgres: %r", exc)
            return None

    # --- seat holds -------------------------------------------------------
    async def try_hold(self, seat_ids: list[int], hold_id: UUID, ttl_s: int) -> bool:
        """False only if someone else certainly holds one of the seats."""
        taken = await self._run(self.redis.eval(TAKE_ALL, len(seat_ids), *_hold_keys(seat_ids), str(hold_id), ttl_s))
        return taken is None or bool(taken)  # None: Redis is down, so let Postgres decide

    async def record_hold(self, seat_ids: list[int], hold_id: UUID, ttl_s: int) -> None:
        """Mirror a hold that Postgres has already granted."""
        async def write():
            async with self.redis.pipeline(transaction=False) as pipe:
                for key in _hold_keys(seat_ids):
                    pipe.set(key, str(hold_id), ex=ttl_s)
                await pipe.execute()
        await self._run(write())

    async def extend_hold(self, seat_ids: list[int], hold_id: UUID, ttl_s: int) -> None:
        await self._run(self.redis.eval(EXTEND_IF_MINE, len(seat_ids), *_hold_keys(seat_ids), str(hold_id), ttl_s))

    async def drop_hold(self, seat_ids: list[int], hold_id: UUID) -> None:
        await self._run(self.redis.eval(DELETE_IF_MINE, len(seat_ids), *_hold_keys(seat_ids), str(hold_id)))

    # --- live updates -----------------------------------------------------
    async def publish(self, event_id: int, seat_ids: list[int], status: str) -> None:
        """Tell every API process, and through them every open seat map (app/live.py)."""
        await self._run(self.redis.publish(f"live:{event_id}", json.dumps({"ids": seat_ids, "status": status})))

    async def count_viewers(self, event_id: int, connections: list[str]) -> int | None:
        """Refresh our own viewers and count everyone's. Crashed servers' viewers fade out."""
        async def count():
            now, key = time.time(), f"viewers:{event_id}"
            async with self.redis.pipeline(transaction=False) as pipe:
                if connections:
                    pipe.zadd(key, dict.fromkeys(connections, now))
                pipe.zremrangebyscore(key, 0, now - VIEWER_TTL_S)
                pipe.expire(key, VIEWER_TTL_S * 2)
                pipe.zcard(key)
                return (await pipe.execute())[-1]
        return await self._run(count())

    async def drop_viewer(self, event_id: int, connection: str) -> None:
        await self._run(self.redis.zrem(f"viewers:{event_id}", connection))

    # --- per-event caches -------------------------------------------------
    async def is_sold_out(self, event_id: int) -> bool:
        return bool(await self._run(self.redis.exists(f"event:{event_id}:sold_out")))

    async def mark_sold_out(self, event_id: int) -> None:
        await self._run(self.redis.set(f"event:{event_id}:sold_out", 1, ex=SOLD_OUT_TTL_S))

    async def get_available(self, event_id: int) -> int | None:
        value = await self._run(self.redis.get(f"event:{event_id}:available"))
        return None if value is None else int(value)

    async def set_available(self, event_id: int, count: int) -> None:
        await self._run(self.redis.set(f"event:{event_id}:available", count, ex=AVAILABILITY_TTL_S))

    async def cached(self, name: str, ttl_s: int, load):
        """Return JSON text from Redis, or load it and keep it for ttl_s seconds."""
        body = await self._run(self.redis.get(f"cache:{name}"))
        if body is None:
            value = await load()
            if value is None:
                return None
            body = json.dumps(value)
            await self._run(self.redis.set(f"cache:{name}", body, ex=ttl_s))
        return body

    async def seats_freed(self, event_id: int, seat_ids: list[int]) -> None:
        await self._run(self.redis.delete(f"event:{event_id}:sold_out", f"event:{event_id}:available"))
        await self.publish(event_id, seat_ids, "AVAILABLE")

    # --- limits and the waiting room ---------------------------------------
    async def seconds_until_allowed(self, name: str, rate: float, burst: int) -> int:
        """0 if the request may go ahead. If Redis is down, everything may."""
        return int(await self._run(self.redis.eval(TOKEN_BUCKET, 1, f"limit:{name}", rate, burst)) or 0)

    async def waiting_room(self, event_id: int, user_id: str, rate: int, join: bool) -> tuple[int, int] | None:
        """(ticket or 0, admitted so far), or None if Redis is down."""
        keys = f"queue:{event_id}:state", f"queue:{event_id}:tickets"
        result = await self._run(self.redis.eval(WAITING_ROOM, 2, *keys, user_id, rate, int(join)))
        return None if result is None else (int(result[0]), int(result[1]))
