"""Shows, group bookings, live updates and the database migration."""
import asyncio
import json
import random
from collections import Counter
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import asyncpg
import pytest
import uvicorn
import websockets
from conftest import BASE_URL, login

from app.catalog import ensure_programme
from app.db import MIGRATIONS, migrate
from app.main import app


# --- several seats at once ------------------------------------------------
async def test_group_is_all_or_nothing(api):
    event = await api.new_event(6)
    seats = await api.seat_ids(event)
    assert (await api.hold(event, "ann", seats[2])).status_code == 201
    assert (await api.hold(event, "bob", *seats[:4])).status_code == 409
    # Bob's failed attempt must not leave the other three seats stuck.
    assert (await api.hold(event, "cat", seats[0], seats[1], seats[3])).status_code == 201


async def test_overlapping_groups_never_deadlock_or_share_a_seat(api, state):
    event = await api.new_event(12)
    seats = await api.seat_ids(event)
    await state.cache.redis.flushdb()

    async def grab(i):
        wanted = random.sample(seats, 3)  # random order, so the server has to sort them
        r = await api.hold(event, f"g{i}", *wanted)
        return [s["seat_id"] for s in r.json()["seats"]] if r.status_code == 201 else r.json()["error"]

    results = await asyncio.gather(*(grab(i) for i in range(150)))
    won = [seat for r in results if isinstance(r, list) for seat in r]
    assert won and len(won) == len(set(won))
    assert {r for r in results if isinstance(r, str)} <= {"SEAT_HELD"}


async def test_overlapping_groups_are_safe_without_redis(api, state, monkeypatch):
    from redis.exceptions import ConnectionError as RedisDown
    event = await api.new_event(6)
    seats = await api.seat_ids(event)

    async def fail(*args, **kwargs):
        raise RedisDown("redis is down")
    monkeypatch.setattr(state.cache.redis, "execute_command", fail)
    results = await asyncio.gather(*(api.hold(event, f"g{i}", *random.sample(seats, 3)) for i in range(60)))
    assert set(Counter(r.status_code for r in results)) == {201, 409}  # a deadlock would be a 500
    won = [s["seat_id"] for r in results if r.status_code == 201 for s in r.json()["seats"]]
    assert len(won) == len(set(won))


async def test_group_is_paid_as_one_order(api):
    event = await api.new_event(5)
    held = (await api.hold(event, "ann", count=3)).json()
    assert held["total_paise"] == 3 * 49900
    paid = await api.pay("ann", held["hold_id"], f"group-{event}")
    assert paid.json()["seats"] == ["A1", "A2", "A3"] and paid.json()["amount_paise"] == 3 * 49900
    audit = await api.audit(event)
    assert (audit["booked_seats"], audit["confirmed_orders"], audit["captured_charges"]) == (3, 1, 1)
    [booking] = (await api.client.get(f"/me/bookings?event_id={event}", headers=login("ann"))).json()
    assert booking["seats"] == ["A1", "A2", "A3"]
    assert (await api.hold(event, "bob", count=3)).json()["error"] == "NOT_ENOUGH_SEATS"
    assert (await api.hold(event, "ann", count=2)).json()["error"] == "SEAT_LIMIT"  # 3 + 2 > 4


async def test_payment_page_survives_refresh_and_is_private(api):
    event = await api.new_event(2)
    hold = (await api.hold(event, "ann", count=2)).json()["hold_id"]
    mine = await api.client.get(f"/holds/{hold}", headers=login("ann"))
    assert len(mine.json()["seats"]) == 2 and 290 < mine.json()["seconds_left"] <= 300
    assert (await api.client.get(f"/holds/{hold}", headers=login("eve"))).status_code == 404


# --- titles and shows -----------------------------------------------------
async def test_programme_is_listed_and_not_duplicated(api, state):
    await asyncio.gather(*(ensure_programme(state.pool) for _ in range(3)))
    count = await state.pool.fetchval("SELECT count(*) FROM events WHERE title_id IS NOT NULL")
    await ensure_programme(state.pool)
    assert await state.pool.fetchval("SELECT count(*) FROM events WHERE title_id IS NOT NULL") == count
    titles = (await api.client.get("/titles")).json()
    assert len(titles) == 6
    title = (await api.client.get("/titles/monsoon-express")).json()
    show = title["shows"][0]
    assert show["available"] == show["seats"] and show["price_from_paise"] == 22000
    tiers = Counter(s["tier"] for s in (await api.client.get(f"/events/{show['event_id']}/seats")).json())
    assert tiers == {"Recliner": 10, "Prime": 56, "Classic": 28}
    assert (await api.client.get("/titles/nope")).status_code == 404


async def test_shows_that_have_started_cannot_be_booked(api, state):
    event = await api.new_event(1)
    await state.pool.execute(
        "UPDATE events SET starts_at = $2 WHERE id = $1", event, datetime.now(UTC) - timedelta(minutes=1))
    assert (await api.hold(event, "ann")).json()["error"] == "SHOW_STARTED"


# --- live updates ---------------------------------------------------------
@pytest.fixture
async def live_url(state):
    server = uvicorn.Server(uvicorn.Config(app, port=0, lifespan="off", log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield lambda event: f"ws://127.0.0.1:{port}/events/{event}/live"
    server.should_exit = True
    await task


async def next_message(socket, key):
    async with asyncio.timeout(5):
        while True:
            message = json.loads(await socket.recv())
            if key in message:
                return message[key]


async def test_everyone_watching_sees_changes_live(api, live_url):
    event, other = await api.new_event(3), await api.new_event(1)
    seats = [str(s) for s in await api.seat_ids(event)]
    async with websockets.connect(live_url(event)) as one, websockets.connect(live_url(event)) as two:
        assert await next_message(one, "viewers") in (1, 2)
        await api.hold(other, "zed")  # another show: must not appear here
        hold = (await api.hold(event, "ann", count=2)).json()["hold_id"]
        for socket in (one, two):
            assert await next_message(socket, "seats") == dict.fromkeys(seats[:2], "HELD")
        await api.pay("ann", hold, f"live-{event}")
        for socket in (one, two):
            assert await next_message(socket, "seats") == dict.fromkeys(seats[:2], "BOOKED")
        bob = (await api.hold(event, "bob")).json()["hold_id"]
        assert await next_message(one, "seats") == {seats[2]: "HELD"}
        await api.client.delete(f"/holds/{bob}", headers=login("bob"))
        assert await next_message(one, "seats") == {seats[2]: "AVAILABLE"}


async def test_viewer_count_goes_up_and_down(api, live_url):
    event = await api.new_event(1)
    async with websockets.connect(live_url(event)) as one:
        async with websockets.connect(live_url(event)):
            async with asyncio.timeout(6):
                while await next_message(one, "viewers") != 2:
                    pass
        assert await next_message(one, "viewers") == 1


# --- updating a database that already has bookings ------------------------
async def test_migration_keeps_existing_bookings(state):
    admin = await asyncpg.connect(BASE_URL)
    await admin.execute("DROP DATABASE IF EXISTS tickets_migration_test WITH (FORCE)")
    await admin.execute("CREATE DATABASE tickets_migration_test")
    conn = await asyncpg.connect(BASE_URL.rsplit("/", 1)[0] + "/tickets_migration_test")
    try:
        # The database as the first release left it: no migrations table.
        await conn.execute((MIGRATIONS / "001_initial.sql").read_text())
        await conn.execute("INSERT INTO events (name) VALUES ('Demo Concert 1')")
        await conn.execute(
            "INSERT INTO seats (event_id, label, price_paise, status) VALUES (1, 'A1', 100, 'BOOKED'), (1, 'A2', 100, 'AVAILABLE')")
        for seat, status in ((1, "CONFIRMED"), (2, "FAILED")):
            await conn.execute(
                """INSERT INTO orders (id, user_id, seat_id, hold_id, idempotency_key, amount_paise, status, settle_after)
                   VALUES ($1, 'ann', $2, $3, $4, 100, $5, now())""", uuid4(), seat, uuid4(), f"key-{seat}", status)

        await migrate(conn)
        await migrate(conn)  # a second start changes nothing

        rows = await conn.fetch(
            """SELECT o.status, o.event_id, os.seat_id, os.confirmed
                 FROM orders o JOIN order_seats os ON os.order_id = o.id ORDER BY os.seat_id""")
        assert [tuple(r) for r in rows] == [("CONFIRMED", 1, 1, True), ("FAILED", 1, 2, False)]
        with pytest.raises(asyncpg.UniqueViolationError):  # the safety net still works
            order = await conn.fetchval("SELECT id FROM orders WHERE status = 'FAILED'")
            await conn.execute("INSERT INTO order_seats VALUES ($1, 1, true)", order)
    finally:
        await conn.close()
        await admin.execute("DROP DATABASE tickets_migration_test WITH (FORCE)")
        await admin.close()
