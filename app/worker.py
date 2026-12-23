"""Background worker. Run with: python -m app.worker

Every second it finishes orders left behind by a crash and
puts expired holds back on sale. It also keeps the demo programme filled. Running several copies is safe.
"""
import asyncio
import logging
import os
import time

import asyncpg

from app import metrics
from app.cache import Cache
from app.catalog import ensure_programme
from app.config import settings
from app.db import create_pool
from app.holds import release_expired
from app.orders import settle_abandoned
from app.payments import MockGateway

log = logging.getLogger("worker")


async def update_gauges(pool: asyncpg.Pool) -> None:
    rows = await pool.fetch(
        """SELECT e.id, e.name, st.status, count(s.id) AS seats
             FROM (SELECT id, name FROM events ORDER BY id DESC LIMIT 5) e
             CROSS JOIN (VALUES ('AVAILABLE'), ('HELD'), ('BOOKED')) st(status)
             LEFT JOIN seats s ON s.event_id = e.id AND s.status = st.status
            GROUP BY 1, 2, 3""")
    metrics.seats_by_status.clear()  # forget events that are no longer recent
    for row in rows:
        metrics.seats_by_status.labels(f"{row['id']}: {row['name']}", row["status"].lower()).set(row["seats"])
    metrics.unsettled_orders.set(
        await pool.fetchval("SELECT count(*) FROM orders WHERE status IN ('PENDING', 'REFUND_DUE')"))


async def run(pool: asyncpg.Pool, cache: Cache, gateway: MockGateway, gauges: bool) -> None:
    log.info("Worker started")
    next_programme = 0.0
    while True:
        try:
            # Orders first: a paid order must be booked before its hold can expire.
            if settled := await settle_abandoned(pool, cache, gateway):
                log.info("Settled %d abandoned orders", settled)
            if released := await release_expired(pool, cache):
                metrics.expired_holds.inc(released)
                log.info("Released %d expired holds", released)
            if settings.seed_demo and time.monotonic() >= next_programme:
                await ensure_programme(pool)
                next_programme = time.monotonic() + 300
            if gauges:
                await update_gauges(pool)
        except Exception:
            log.exception("Worker pass failed, retrying")
        await asyncio.sleep(settings.worker_interval_s)


async def main() -> None:
    settings.check()
    if port := int(os.getenv("WORKER_METRICS_PORT", "0")):
        from prometheus_client import start_http_server
        start_http_server(port)
    pool, cache = await create_pool(), Cache()
    await run(pool, cache, MockGateway(pool), gauges=bool(port))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
