"""Checkout: pay for a held seat exactly once.

    1. claim the Idempotency-Key       (short transaction)
    2. check the hold, create an order (short transaction, seat row locked)
    3. take the payment                (NO transaction or lock: it is a slow network call)
    4. book the seat, save the response (short transaction, seat row locked)

A crash between any two steps leaves a PENDING order, which the client's retry or
the background worker finishes. The order id identifies the payment at the
gateway, so repeating step 3 never charges twice.

Lock order is always seats (by id), then order. Keeping it the same everywhere is what
prevents deadlocks.
"""
import asyncio
import hashlib
import logging
from uuid import UUID, uuid4

import asyncpg

from app import metrics
from app.cache import Cache
from app.config import settings
from app.errors import ApiError
from app.payments import MockGateway

log = logging.getLogger(__name__)
Response = tuple[int, dict]

# After the worker may step in, the seat stays held a little longer so that a
# successful payment can still be turned into a booking.
SETTLE_MARGIN_S = 60


async def checkout(
    pool: asyncpg.Pool, cache: Cache, gateway: MockGateway,
    user_id: str, key: str, hold_id: UUID, card_token: str,
) -> tuple[Response, bool]:
    """Returns the response and whether it is a replay of an earlier one."""
    request_hash = hashlib.sha256(f"{hold_id}:{card_token}".encode()).hexdigest()
    saved = await _claim_key(pool, user_id, key, request_hash)
    if saved:
        return saved, True

    try:
        order, seat_ids = await _create_or_resume_order(pool, user_id, key, hold_id)
    except ApiError:
        # Nothing was charged, so forget the key and let the client try it again.
        await pool.execute(
            "DELETE FROM idempotency_keys WHERE user_id = $1 AND key = $2 AND response_code IS NULL", user_id, key
        )
        raise
    await cache.extend_hold(seat_ids, hold_id, settings.stale_after_s + SETTLE_MARGIN_S)

    try:
        captured = await asyncio.wait_for(gateway.charge(order, card_token), settings.payment_timeout_s)
    except TimeoutError:
        # We do not know if the card was charged. Leave the order PENDING and
        # unlock the key, so a retry can ask the gateway again straight away.
        log.warning("Payment timed out for order %s", order["id"])
        await pool.execute(
            "UPDATE idempotency_keys SET locked_at = '-infinity' WHERE user_id = $1 AND key = $2", user_id, key
        )
        raise ApiError(
            504, "PAYMENT_TIMEOUT", "Payment outcome unknown. Retry with the same Idempotency-Key."
        ) from None

    return await settle(pool, cache, gateway, order["id"], captured), False


async def _claim_key(pool: asyncpg.Pool, user_id: str, key: str, request_hash: str) -> Response | None:
    """Returns the saved response if there is one, or None if we now own the key."""
    # The primary key lets exactly one of many simultaneous retries insert.
    if await pool.fetchval(
        """INSERT INTO idempotency_keys (user_id, key, request_hash) VALUES ($1, $2, $3)
           ON CONFLICT DO NOTHING RETURNING true""",
        user_id, key, request_hash,
    ):
        return None

    row = await pool.fetchrow("SELECT * FROM idempotency_keys WHERE user_id = $1 AND key = $2", user_id, key)
    if row and row["request_hash"] != request_hash:
        raise ApiError(422, "KEY_REUSED", "This Idempotency-Key was used for a different request")
    if row and row["response_code"] is not None:
        return row["response_code"], row["response_body"]

    # Still running, or its server crashed. Take over only when it is stale;
    # the single UPDATE means only one retry can win the takeover.
    if await pool.fetchval(
        """UPDATE idempotency_keys SET locked_at = clock_timestamp()
            WHERE user_id = $1 AND key = $2 AND response_code IS NULL
              AND locked_at < clock_timestamp() - make_interval(secs => $3)
        RETURNING true""",
        user_id, key, float(settings.stale_after_s),
    ):
        return None
    raise ApiError(409, "REQUEST_IN_PROGRESS", "The first request with this key is still running. Retry shortly.")


async def _create_or_resume_order(
    pool: asyncpg.Pool, user_id: str, key: str, hold_id: UUID
) -> tuple[asyncpg.Record, list[int]]:
    async with pool.acquire() as conn, conn.transaction():
        order = await conn.fetchrow("SELECT * FROM orders WHERE user_id = $1 AND idempotency_key = $2", user_id, key)
        if order:  # an earlier attempt with this key crashed or timed out
            rows = await conn.fetch("SELECT seat_id FROM order_seats WHERE order_id = $1", order["id"])
            return order, [row["seat_id"] for row in rows]

        seats = await conn.fetch(
            """SELECT id, event_id, price_paise, status = 'HELD' AND hold_expires_at <= clock_timestamp() AS expired
                 FROM seats WHERE hold_id = $1 AND held_by = $2 ORDER BY id FOR UPDATE""",
            hold_id, user_id,
        )
        if not seats or any(seat["expired"] for seat in seats):
            raise ApiError(409, "HOLD_EXPIRED", "Your hold has expired. Please pick your seats again.")
        earlier = await conn.fetchrow(
            """SELECT count(*) AS attempts, count(*) FILTER (WHERE status IN ('PENDING', 'CONFIRMED')) AS live
                 FROM orders WHERE hold_id = $1""",
            hold_id,
        )
        if earlier["live"]:
            raise ApiError(409, "ALREADY_ORDERED", "This hold has already been paid for or is being paid for")
        if earlier["attempts"] >= settings.max_payment_attempts:
            # Each attempt tops up the hold, so without a cap a seat could be kept forever.
            raise ApiError(409, "TOO_MANY_ATTEMPTS", "Too many failed payments. Please pick your seats again.")

        order = await conn.fetchrow(
            """INSERT INTO orders (id, user_id, event_id, hold_id, idempotency_key, amount_paise, settle_after)
               VALUES ($1, $2, $3, $4, $5, $6, clock_timestamp() + make_interval(secs => $7)) RETURNING *""",
            uuid4(), user_id, seats[0]["event_id"], hold_id, key, sum(seat["price_paise"] for seat in seats),
            float(settings.stale_after_s),
        )
        seat_ids = [seat["id"] for seat in seats]
        await conn.execute(
            "INSERT INTO order_seats (order_id, seat_id) SELECT $1, unnest($2::bigint[])", order["id"], seat_ids
        )
        await conn.execute(
            """UPDATE seats SET hold_expires_at = GREATEST(hold_expires_at, $2::timestamptz + make_interval(secs => $3))
                WHERE id = ANY($1::bigint[])""",
            seat_ids, order["settle_after"], float(SETTLE_MARGIN_S),
        )
        return order, seat_ids


async def settle(
    pool: asyncpg.Pool, cache: Cache, gateway: MockGateway, order_id: UUID, captured: bool | None
) -> Response:
    """Turn a payment result into the final order state. Safe to call repeatedly.

    captured is None when the gateway has no record of a payment.
    """
    async with pool.acquire() as conn, conn.transaction():
        seats = await conn.fetch(
            """SELECT s.* FROM seats s JOIN order_seats os ON os.seat_id = s.id
                WHERE os.order_id = $1 ORDER BY s.id FOR UPDATE OF s""", order_id
        )
        seat_ids = [seat["id"] for seat in seats]
        order = await conn.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)

        if order["status"] == "PENDING":
            still_held = all(s["status"] == "HELD" and s["hold_id"] == order["hold_id"] for s in seats)
            if captured and still_held:
                status, response = "CONFIRMED", (201, {
                    "order_id": str(order_id), "status": "CONFIRMED", "event_id": order["event_id"],
                    "seats": [seat["label"] for seat in seats], "amount_paise": order["amount_paise"],
                })
                await conn.execute(
                    "UPDATE seats SET status = 'BOOKED', hold_expires_at = NULL WHERE id = ANY($1::bigint[])", seat_ids
                )
                await conn.execute("UPDATE order_seats SET confirmed = true WHERE order_id = $1", order_id)
            elif captured:  # paid, but the hold ran out and a seat is gone
                status, response = "REFUND_DUE", (409, {
                    "error": "SEAT_LOST", "message": "The hold expired during payment. Your card is being refunded."})
            else:
                status, response = "FAILED", (402, {
                    "error": "PAYMENT_FAILED",
                    "message": "Payment did not go through. If any money was taken, it will be refunded."})
            # The saved response commits together with the booking, so a retry
            # can never see one without the other.
            await conn.execute(
                "UPDATE idempotency_keys SET response_code = $3, response_body = $4 WHERE user_id = $1 AND key = $2",
                order["user_id"], order["idempotency_key"], *response,
            )
            metrics.orders_total.labels(status.lower()).inc()
        else:  # someone else (retry or worker) settled it first
            row = await conn.fetchrow(
                "SELECT response_code, response_body FROM idempotency_keys WHERE user_id = $1 AND key = $2",
                order["user_id"], order["idempotency_key"],
            )
            response = (row["response_code"], row["response_body"])
            # Written off as FAILED, but the money arrived late: give it back.
            status = "REFUND_DUE" if captured and order["status"] == "FAILED" else order["status"]

        order = await conn.fetchrow(
            "UPDATE orders SET status = $2, updated_at = now() WHERE id = $1 RETURNING *", order_id, status
        )

    if status == "CONFIRMED":
        await cache.drop_hold(seat_ids, order["hold_id"])
        await cache.publish(order["event_id"], seat_ids, "BOOKED")
    elif status == "REFUND_DUE":
        await refund(pool, gateway, order)
    return response


async def refund(pool: asyncpg.Pool, gateway: MockGateway, order: asyncpg.Record) -> None:
    # REFUND_DUE is saved before calling the gateway, so if we crash here the
    # worker finds the order and refunds it.
    await gateway.refund(order)
    await pool.execute(
        "UPDATE orders SET status = 'REFUNDED', updated_at = now() WHERE id = $1 AND status = 'REFUND_DUE'",
        order["id"],
    )


async def settle_abandoned(pool: asyncpg.Pool, cache: Cache, gateway: MockGateway) -> int:
    """Finish orders nobody came back for, using the gateway's records as truth."""
    rows = await pool.fetch(
        """SELECT * FROM orders
            WHERE (status = 'PENDING' AND settle_after < clock_timestamp())
               OR (status = 'REFUND_DUE' AND updated_at < clock_timestamp() - make_interval(secs => $1))
            ORDER BY created_at LIMIT 100""",
        float(settings.stale_after_s),
    )
    for order in rows:
        try:
            if order["status"] == "REFUND_DUE":
                await refund(pool, gateway, order)
            else:
                await settle(pool, cache, gateway, order["id"], await gateway.lookup(order))
        except Exception:  # one bad order must not block the rest
            log.exception("Could not settle order %s, will retry", order["id"])
    return len(rows)
