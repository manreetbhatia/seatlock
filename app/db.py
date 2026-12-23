import json
import logging
from pathlib import Path

import asyncpg

from app.config import settings

log = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).parent / "migrations"


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def migrate(conn: asyncpg.Connection) -> None:
    """Run each migration file once, in order. All or nothing: Postgres can roll back DDL."""
    async with conn.transaction():
        # Several processes start together; only one may migrate at a time.
        await conn.execute("SELECT pg_advisory_xact_lock(727001)")
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY)")
        done = {row["name"] for row in await conn.fetch("SELECT name FROM schema_migrations")}
        for file in sorted(MIGRATIONS.glob("*.sql")):
            if file.name not in done:
                log.info("Applying migration %s", file.name)
                await conn.execute(file.read_text())
                await conn.execute("INSERT INTO schema_migrations VALUES ($1)", file.name)


async def create_pool() -> asyncpg.Pool:
    # Migrate first: pooled connections must not remember the old table shapes.
    conn = await asyncpg.connect(settings.database_url)
    try:
        await migrate(conn)
    finally:
        await conn.close()
    return await asyncpg.create_pool(
        settings.database_url, min_size=2, max_size=settings.db_pool_size, init=_init_connection
    )


async def create_event(
    conn: asyncpg.Connection, name: str, seats: int, price_paise: int, queue_rate: int | None = None
) -> int:
    """A plain event with one price, ten seats to a row."""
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
