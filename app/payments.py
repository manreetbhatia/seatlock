"""A simulated payment company, so the project runs without an account anywhere.

It behaves like a real one in the ways that matter here: it is slow, it can
decline, and charging twice for the same order returns the first charge instead
of taking money again. Card token "tok_decline" is always declined.

To use a real gateway, write a class with the same three methods.
"""
import asyncio

import asyncpg

from app.config import settings


class MockGateway:
    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool

    async def charge(self, order: asyncpg.Record, card_token: str) -> bool:
        """True if the money was taken, False if the card was declined."""
        await asyncio.sleep(settings.mock_latency_s / 2)  # request travels
        await self._pool.execute(
            """INSERT INTO mock_charges (order_id, amount_paise, status)
               VALUES ($1, $2, $3) ON CONFLICT (order_id) DO NOTHING""",
            order["id"], order["amount_paise"], "DECLINED" if card_token == "tok_decline" else "CAPTURED",
        )
        captured = await self.lookup(order)
        await asyncio.sleep(settings.mock_latency_s / 2)  # response travels
        return captured

    async def lookup(self, order: asyncpg.Record) -> bool | None:
        """What happened to this order's payment? None if it was never attempted."""
        status = await self._pool.fetchval("SELECT status FROM mock_charges WHERE order_id = $1", order["id"])
        return None if status is None else status == "CAPTURED"

    async def refund(self, order: asyncpg.Record) -> None:
        """Give the money back. Safe to repeat."""
        await self._pool.execute(
            "UPDATE mock_charges SET status = 'REFUNDED' WHERE order_id = $1 AND status = 'CAPTURED'", order["id"]
        )
