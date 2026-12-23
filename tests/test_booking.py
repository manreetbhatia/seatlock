"""Each test is one of the failures this project exists to prevent."""
import asyncio
from collections import Counter

import pytest
from conftest import login
from redis.exceptions import ConnectionError as RedisConnectionError

from app import orders
from app.config import settings
from app.holds import release_expired
from app.orders import settle_abandoned


def codes(responses) -> Counter:
    return Counter(r.status_code for r in responses)


async def expire_hold(state, seat_id: int) -> None:
    """Fast-forward five minutes for one seat."""
    await state.pool.execute("UPDATE seats SET hold_expires_at = now() - interval '1 second' WHERE id = $1", seat_id)
    await state.cache.redis.delete(f"hold:seat:{seat_id}")


async def age_orders(state) -> None:
    await state.pool.execute(
        """UPDATE orders SET updated_at = now() - interval '1 hour', settle_after = now()
            WHERE status IN ('PENDING', 'REFUND_DUE')""")


@pytest.fixture
def redis_down(state, monkeypatch):
    async def fail(*args, **kwargs):
        raise RedisConnectionError("redis is down")
    monkeypatch.setattr(state.cache.redis, "execute_command", fail)


# --- double booking -------------------------------------------------------
async def test_200_users_click_the_same_seat(api):
    event = await api.new_event(1)
    [seat] = await api.seat_ids(event)
    responses = await asyncio.gather(*(api.hold(event, f"u{i}", seat) for i in range(200)))
    assert codes(responses) == {201: 1, 409: 199}


async def test_postgres_alone_prevents_double_booking_when_redis_is_down(api, redis_down):
    event = await api.new_event(1)
    [seat] = await api.seat_ids(event)
    responses = await asyncio.gather(*(api.hold(event, f"u{i}", seat) for i in range(100)))
    assert codes(responses) == {201: 1, 409: 99}
    winner, held = next((i, r) for i, r in enumerate(responses) if r.status_code == 201)
    assert (await api.pay(f"u{winner}", held.json()["hold_id"], "redis-down-1")).status_code == 201


async def test_300_users_race_for_50_seats(api):
    event = await api.new_event(50)

    async def buy(i):
        held = await api.hold(event, f"u{i}")
        return await api.pay(f"u{i}", held.json()["hold_id"], f"order-{event}-{i}") if held.status_code == 201 else held

    responses = await asyncio.gather(*(buy(i) for i in range(300)))
    assert codes(responses) == {201: 50, 409: 250}
    assert await api.audit(event) == {
        "seats": 50, "booked_seats": 50, "confirmed_orders": 50, "distinct_seats_sold": 50, "captured_charges": 50}


# --- double charging ------------------------------------------------------
async def test_simultaneous_retries_charge_once(api):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    responses = await asyncio.gather(*(api.pay("ann", hold, f"retry-{event}") for _ in range(20)))
    assert codes(responses)[201] >= 1
    assert {r.json()["error"] for r in responses if r.status_code != 201} <= {"REQUEST_IN_PROGRESS"}
    assert (await api.audit(event))["captured_charges"] == 1


async def test_later_retry_gets_the_same_response(api):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    first = await api.pay("ann", hold, f"again-{event}")
    second = await api.pay("ann", hold, f"again-{event}")
    assert first.status_code == second.status_code == 201
    assert first.json() == second.json()
    assert second.headers["Idempotent-Replayed"] == "true"


async def test_key_cannot_be_reused_for_another_request(api):
    event = await api.new_event(2)
    holds = [(await api.hold(event, "ann")).json()["hold_id"] for _ in range(2)]
    assert (await api.pay("ann", holds[0], f"reuse-{event}")).status_code == 201
    assert (await api.pay("ann", holds[1], f"reuse-{event}")).status_code == 422


async def test_double_click_with_two_different_keys_charges_once(api):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    responses = await asyncio.gather(*(api.pay("ann", hold, f"click-{event}-{i}") for i in range(10)))
    assert codes(responses) == {201: 1, 409: 9}
    assert (await api.audit(event))["captured_charges"] == 1


async def test_failed_payments_cannot_keep_a_seat_forever(api):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    codes_seen = [(await api.pay("ann", hold, f"{event}-try-{i}", "tok_decline")).status_code for i in range(6)]
    assert codes_seen == [402] * 5 + [409]


# --- payment failures and crashes -----------------------------------------
async def test_declined_card_keeps_the_hold(api):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    assert (await api.pay("ann", hold, f"card1-{event}", "tok_decline")).status_code == 402
    assert (await api.pay("ann", hold, f"card2-{event}")).status_code == 201


async def test_retry_after_payment_timeout_charges_once(api, monkeypatch):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    with monkeypatch.context() as slow:
        # The provider takes the money, but its reply arrives too late.
        slow.setattr(settings, "mock_latency_s", 1.0)
        slow.setattr(settings, "payment_timeout_s", 0.8)
        assert (await api.pay("ann", hold, f"slow-{event}")).status_code == 504
    assert (await api.audit(event))["captured_charges"] == 1
    assert (await api.pay("ann", hold, f"slow-{event}")).status_code == 201
    audit = await api.audit(event)
    assert (audit["booked_seats"], audit["captured_charges"]) == (1, 1)


async def crash_after_charge(api, monkeypatch, event, hold, key):
    async def crash(*args):
        raise RuntimeError("server died")
    with monkeypatch.context() as broken:
        broken.setattr(orders, "settle", crash)
        with pytest.raises(RuntimeError):
            await api.pay("ann", hold, key)


async def test_worker_books_the_seat_if_server_crashed_after_charging(api, state, monkeypatch):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    await crash_after_charge(api, monkeypatch, event, hold, f"crash-{event}")
    assert (await api.audit(event))["booked_seats"] == 0

    await age_orders(state)
    await settle_abandoned(state.pool, state.cache, state.gateway)
    audit = await api.audit(event)
    assert (audit["booked_seats"], audit["captured_charges"]) == (1, 1)
    assert (await api.pay("ann", hold, f"crash-{event}")).status_code == 201  # client retry sees success


async def test_refund_if_seat_was_lost_before_payment_settled(api, state, monkeypatch):
    event = await api.new_event(1)
    held = (await api.hold(event, "ann")).json()
    await crash_after_charge(api, monkeypatch, event, held["hold_id"], f"lost-{event}")
    await expire_hold(state, held["seats"][0]["seat_id"])
    bob = await api.hold(event, "bob")
    assert (await api.pay("bob", bob.json()["hold_id"], f"bob-{event}")).status_code == 201

    await age_orders(state)
    await settle_abandoned(state.pool, state.cache, state.gateway)
    assert await state.pool.fetchval("SELECT status FROM orders WHERE hold_id = $1", held["hold_id"]) == "REFUNDED"
    audit = await api.audit(event)
    assert (audit["confirmed_orders"], audit["captured_charges"]) == (1, 1)  # only bob paid


# --- hold expiry ----------------------------------------------------------
async def test_expired_hold_cannot_be_paid_and_seat_goes_to_the_next_user(api, state):
    event = await api.new_event(1)
    held = (await api.hold(event, "ann")).json()
    assert (await api.hold(event, "bob", held["seats"][0]["seat_id"])).json()["error"] == "SEAT_HELD"
    await expire_hold(state, held["seats"][0]["seat_id"])
    assert (await api.pay("ann", held["hold_id"], f"late-{event}")).json()["error"] == "HOLD_EXPIRED"
    assert (await api.hold(event, "bob", held["seats"][0]["seat_id"])).status_code == 201


async def test_worker_puts_expired_seats_back_on_sale(api, state):
    event = await api.new_event(1)
    held = (await api.hold(event, "ann")).json()
    assert (await api.hold(event, "bob")).json()["error"] == "SOLD_OUT"  # also caches "sold out"
    await state.pool.execute("UPDATE seats SET hold_expires_at = now() WHERE id = $1", held["seats"][0]["seat_id"])
    # Two workers at once must not trip over each other.
    released = await asyncio.gather(*(release_expired(state.pool, state.cache) for _ in range(2)))
    assert sum(released) == 1
    assert (await api.hold(event, "bob", held["seats"][0]["seat_id"])).status_code == 201


async def test_released_hold_and_wrong_user(api):
    event = await api.new_event(1)
    hold = (await api.hold(event, "ann")).json()["hold_id"]
    assert (await api.client.delete(f"/holds/{hold}", headers=login("eve"))).status_code == 404
    assert (await api.pay("eve", hold, f"steal-{event}")).status_code == 409
    assert (await api.client.delete(f"/holds/{hold}", headers=login("ann"))).status_code == 204
    assert (await api.hold(event, "bob")).status_code == 201
