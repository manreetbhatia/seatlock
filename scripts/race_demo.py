"""Shows the double-booking bug, then three ways to fix it.

100 buyers race for one seat using plain SQL on a scratch table.
Run with: python -m scripts.race_demo
"""
import asyncio
import time

import asyncpg

from app.config import settings

BUYERS = 100


async def naive(conn) -> bool:
    """Read, then write. Everyone reads "free" before anyone writes. This is the bug."""
    if await conn.fetchval("SELECT booked_by FROM race_demo WHERE id = 1") is not None:
        return False
    await conn.execute("UPDATE race_demo SET booked_by = 'me' WHERE id = 1")
    return True


async def pessimistic(conn) -> bool:
    """SELECT ... FOR UPDATE: lock the row first, so others wait their turn."""
    async with conn.transaction():
        if await conn.fetchval("SELECT booked_by FROM race_demo WHERE id = 1 FOR UPDATE") is not None:
            return False
        await conn.execute("UPDATE race_demo SET booked_by = 'me' WHERE id = 1")
        return True


async def optimistic(conn) -> bool:
    """No lock while reading. The write only counts if the version has not moved."""
    row = await conn.fetchrow("SELECT booked_by, version FROM race_demo WHERE id = 1")
    if row["booked_by"] is not None:
        return False
    # A loser would normally re-read and retry; here the seat is gone, so it stops.
    return await conn.fetchval(
        "UPDATE race_demo SET booked_by = 'me', version = version + 1 WHERE id = 1 AND version = $1 RETURNING true",
        row["version"],
    ) is True


async def atomic(conn) -> bool:
    """Check and write in one statement; Postgres locks the row for us."""
    return await conn.fetchval(
        "UPDATE race_demo SET booked_by = 'me' WHERE id = 1 AND booked_by IS NULL RETURNING true") is True


async def main() -> None:
    async with asyncpg.create_pool(settings.database_url, min_size=20, max_size=20) as pool:
        await pool.execute("DROP TABLE IF EXISTS race_demo")
        await pool.execute("CREATE TABLE race_demo (id int PRIMARY KEY, booked_by text, version int NOT NULL DEFAULT 0)")

        async def attempt(strategy) -> bool:
            async with pool.acquire() as conn:
                return await strategy(conn)

        print(f"{BUYERS} buyers, 1 seat")
        for strategy in (naive, pessimistic, optimistic, atomic):
            await pool.execute("TRUNCATE race_demo")
            await pool.execute("INSERT INTO race_demo (id) VALUES (1)")
            start = time.perf_counter()
            sold = sum(await asyncio.gather(*(attempt(strategy) for _ in range(BUYERS))))
            ms = (time.perf_counter() - start) * 1000
            print(f"  {strategy.__name__:<12} sold {sold:>2} times in {ms:5.0f} ms  {'OK' if sold == 1 else 'DOUBLE BOOKED'}")
        await pool.execute("DROP TABLE race_demo")


if __name__ == "__main__":
    asyncio.run(main())
