import json
from pathlib import Path

import asyncpg

from app.config import settings

SCHEMA = (Path(__file__).parent / "schema.sql").read_text()


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool() -> asyncpg.Pool:
    pool = await asyncpg.create_pool(
        settings.database_url, min_size=2, max_size=settings.db_pool_size, init=_init_connection
    )
    async with pool.acquire() as conn, conn.transaction():
        # Several API processes start together; only one may create tables at a time.
        await conn.execute("SELECT pg_advisory_xact_lock(727001)")
        await conn.execute(SCHEMA)
    return pool


async def create_event(
    conn: asyncpg.Connection, name: str, seats: int, price_paise: int, queue_rate: int | None = None
) -> int:
    event_id = await conn.fetchval(
        "INSERT INTO events (name, queue_rate) VALUES ($1, $2) RETURNING id", name, queue_rate
    )
    await conn.execute(
        """INSERT INTO seats (event_id, label, price_paise)
           SELECT $1, chr(65 + (n - 1) / 10 % 26) || CASE WHEN n > 260 THEN ((n - 1) / 260)::text || '-' ELSE '' END
                      || ((n - 1) % 10 + 1), $3
             FROM generate_series(1, $2::int) n ORDER BY n""",
        event_id, seats, price_paise,
    )
    return event_id


async def ensure_demo_event(pool: asyncpg.Pool) -> None:
    """Keep one event on sale, so the public demo is never sold out for good."""
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(727002)")
        latest = await conn.fetchrow("SELECT id FROM events WHERE name LIKE 'Demo Concert%' ORDER BY id DESC LIMIT 1")
        if latest and await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM seats WHERE event_id = $1 AND status <> 'BOOKED')", latest["id"]
        ):
            return
        number = await conn.fetchval("SELECT count(*) + 1 FROM events WHERE name LIKE 'Demo Concert%'")
        await create_event(conn, f"Demo Concert {number}", 50, 49900)
