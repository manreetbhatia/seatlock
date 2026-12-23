import os

# Set before the app reads its settings. Tests use their own database.
BASE_URL = os.getenv("DATABASE_URL", "postgresql://tickets:tickets@localhost:5432/tickets")
TEST_DB = "tickets_test"
os.environ["DATABASE_URL"] = BASE_URL.rsplit("/", 1)[0] + f"/{TEST_DB}"
os.environ["REDIS_URL"] = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15")
os.environ.update({
    "PAYMENT_LATENCY_S": "0.02", "SEED_DEMO": "false",
    "RATE_LIMIT_ENABLED": "false",  # the tests that need it turn it on
    "ADMIN_PASSWORD": "test-admin-password",
})

import asyncpg
import httpx
import pytest

from app.auth import make_token
from app.main import app


@pytest.fixture(scope="session")
async def state():
    admin = await asyncpg.connect(BASE_URL)
    await admin.execute(f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)")
    await admin.execute(f"CREATE DATABASE {TEST_DB}")
    await admin.close()
    async with app.router.lifespan_context(app):
        await app.state.cache.redis.flushdb()
        yield app.state


def login(user: str, role: str = "user") -> dict[str, str]:
    return {"Authorization": f"Bearer {make_token(user, role)}"}


class Api:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def new_event(self, seats: int, queue_rate: int | None = None) -> int:
        r = await self.client.post(
            "/events", json={"name": "Test show", "seats": seats, "queue_rate": queue_rate},
            headers=login("boss", "admin"))
        assert r.status_code == 201
        return r.json()["event_id"]

    async def seat_ids(self, event_id: int) -> list[int]:
        return [s["seat_id"] for s in (await self.client.get(f"/events/{event_id}/seats")).json()]

    async def hold(self, event_id: int, user: str, *seat_ids: int, count: int = 1):
        return await self.client.post(
            f"/events/{event_id}/holds", json={"seat_ids": list(seat_ids) or None, "count": count}, headers=login(user))

    async def pay(self, user: str, hold_id: str, key: str, card: str = "tok_visa"):
        return await self.client.post(
            "/orders", json={"hold_id": hold_id, "card_token": card},
            headers={**login(user), "Idempotency-Key": f"test-key-{key}"})

    async def audit(self, event_id: int) -> dict:
        return (await self.client.get(f"/events/{event_id}/audit")).json()


@pytest.fixture
async def api(state):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=60) as client:
        yield Api(client)
