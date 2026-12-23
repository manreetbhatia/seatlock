"""Accounts, limits, the waiting room and metrics."""
import asyncio
from collections import Counter

import pytest
from conftest import login
from redis.exceptions import ConnectionError as RedisConnectionError

from app.config import Settings, settings


# --- accounts -------------------------------------------------------------
async def test_register_log_in_and_book(api):
    account = {"username": "Priya_1", "password": "a long password"}
    assert (await api.client.post("/auth/register", json=account)).status_code == 201
    assert (await api.client.post("/auth/register", json=account)).json()["error"] == "USERNAME_TAKEN"
    assert (await api.client.post("/auth/login", json={**account, "password": "wrong password"})).status_code == 401
    token = (await api.client.post("/auth/login", json={**account, "username": "priya_1"})).json()["access_token"]
    event = await api.new_event(1)
    r = await api.client.post(f"/events/{event}/holds", json={}, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 201


async def test_passwords_are_stored_hashed(api, state):
    await api.client.post("/auth/register", json={"username": "hashcheck", "password": "plain text here"})
    stored = await state.pool.fetchval("SELECT password_hash FROM users WHERE username = 'hashcheck'")
    assert stored.startswith("$argon2id$") and "plain text here" not in stored


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer junk"}])
async def test_booking_needs_a_valid_login(api, headers):
    event = await api.new_event(1)
    assert (await api.client.post(f"/events/{event}/holds", json={}, headers=headers)).status_code == 401


async def test_expired_or_forged_tokens_are_refused(api, monkeypatch):
    event = await api.new_event(1)
    with monkeypatch.context() as m:
        m.setattr(settings, "token_ttl_s", -10)
        expired = login("ann")
    with monkeypatch.context() as m:
        m.setattr(settings, "jwt_secret", "some other secret that is long enough")
        forged = login("ann", "admin")
    for headers in (expired, forged):
        assert (await api.client.post(f"/events/{event}/holds", json={}, headers=headers)).status_code == 401


async def test_only_admins_create_events(api):
    body = {"name": "Mine", "seats": 5}
    assert (await api.client.post("/events", json=body, headers=login("ann"))).status_code == 403
    admin = await api.client.post("/auth/login", json={"username": "admin", "password": "test-admin-password"})
    headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
    assert (await api.client.post("/events", json=body, headers=headers)).status_code == 201


def test_unsafe_production_settings_are_refused():
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        Settings(app_env="production").check()


# --- limits ---------------------------------------------------------------
async def test_one_user_cannot_get_more_than_four_seats_even_in_parallel(api):
    event = await api.new_event(20)
    seats = await api.seat_ids(event)
    results = await asyncio.gather(
        *(api.hold(event, "hoarder", s) for s in seats[:10]), *(api.hold(event, "hoarder") for _ in range(10)))
    assert Counter(r.status_code for r in results) == {201: 4, 409: 16}
    assert (await api.hold(event, "someone_else", seats[-1])).status_code == 201  # refused holds leave nothing behind


async def test_rate_limit_stops_a_bot_but_not_other_users(api, monkeypatch):
    event = await api.new_event(1)
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    bot = await asyncio.gather(*(api.hold(event, "bot") for _ in range(40)))
    refused = [r for r in bot if r.status_code == 429]
    assert 25 <= len(refused) <= 30  # a burst of 10, plus a few refilled meanwhile
    assert int(refused[0].headers["Retry-After"]) >= 1
    assert (await api.hold(event, "human")).status_code == 409  # sold out, not rate limited


async def test_password_guessing_is_slowed_down(api, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    guesses = [await api.client.post("/auth/login", json={"username": "victim", "password": f"guess-{i:04}"})
               for i in range(14)]
    assert guesses[0].status_code == 401 and guesses[-1].status_code == 429


# --- waiting room ---------------------------------------------------------
async def queue(api, method, event, user):
    return (await api.client.request(method, f"/events/{event}/queue", headers=login(user))).json()


async def test_waiting_room_lets_people_in_first_come_first_served(api):
    event = await api.new_event(50, queue_rate=10)
    assert (await api.hold(event, "pushy")).json()["error"] == "WAIT_IN_QUEUE"
    for i in range(20):
        await queue(api, "POST", event, f"q{i}")
    before = await queue(api, "GET", event, "q19")
    assert not before["admitted"] and (await api.hold(event, "q19")).status_code == 403
    assert await queue(api, "POST", event, "q19") == before  # rejoining keeps the same place

    await asyncio.sleep(1.05)  # 10 per second: about the first half
    admitted = [(await queue(api, "GET", event, f"q{i}"))["admitted"] for i in range(20)]
    assert 9 <= sum(admitted) <= 13
    assert admitted == sorted(admitted, reverse=True)  # no one was let in ahead of someone earlier
    assert (await api.hold(event, "q0")).status_code == 201


async def test_quiet_time_does_not_build_up_into_a_flood(api):
    event = await api.new_event(5, queue_rate=5)
    await queue(api, "POST", event, "early")
    await asyncio.sleep(1)
    for i in range(10):
        await queue(api, "POST", event, f"late{i}")
    assert not (await queue(api, "GET", event, "late9"))["admitted"]


async def test_waiting_room_opens_if_redis_is_down(api, state, monkeypatch):
    event = await api.new_event(1, queue_rate=1)

    async def fail(*args, **kwargs):
        raise RedisConnectionError("redis is down")
    monkeypatch.setattr(state.cache.redis, "execute_command", fail)
    assert (await api.hold(event, "ann")).status_code == 201


# --- metrics and pages ----------------------------------------------------
async def test_metrics_and_page(api):
    event = await api.new_event(1)
    await api.hold(event, "ann")
    text = (await api.client.get("/metrics")).text
    assert 'seat_holds_total{result="held"}' in text
    assert 'route="/events/{event_id}/holds"' in text  # patterns, not real ids
    assert "SeatLock" in (await api.client.get("/")).text
