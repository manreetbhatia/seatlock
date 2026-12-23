"""HTTP API. Run with: python -m app.serve"""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app import auth, holds, metrics, orders, queue, worker
from app.cache import Cache
from app.config import settings
from app.db import create_event, create_pool, ensure_demo_event
from app.errors import ApiError
from app.payments import MockGateway

INDEX_HTML = Path(__file__).parent / "static" / "index.html"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.check()
    state = app.state
    state.pool = await create_pool()
    state.cache = Cache()
    state.gateway = MockGateway(state.pool)
    await auth.ensure_admin(state.pool)
    if settings.seed_demo:
        await ensure_demo_event(state.pool)
    # Free hosting plans have no separate worker, so it can run inside the API.
    background = settings.run_worker_in_api and asyncio.create_task(
        worker.run(state.pool, state.cache, state.gateway, gauges=False))
    yield
    if background:
        background.cancel()
    await state.cache.close()
    await state.pool.close()


app = FastAPI(
    title="SeatLock", lifespan=lifespan,
    description="A ticket booking API that never sells a seat twice or charges a buyer twice.",
)
app.add_middleware(metrics.MetricsMiddleware)

UserId = Annotated[str, Depends(auth.current_user)]
LimitedUserId = Annotated[str, Depends(auth.limited_user)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=200)]


@app.exception_handler(ApiError)
async def api_error(_: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(exc.body, exc.status, exc.headers)


class AccountIn(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_-]{3,30}$")
    password: str = Field(min_length=8, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"


class EventIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    seats: int = Field(ge=1, le=10_000)
    price_paise: int = Field(ge=100, le=100_000_000, default=49900, description="49900 is ₹499")
    queue_rate: int | None = Field(
        default=None, ge=1, le=10_000, description="Buyers let in per second. Leave out for no waiting room")


class HoldIn(BaseModel):
    seat_id: int | None = Field(default=None, description="Leave out to get the first free seat")


class HoldOut(BaseModel):
    hold_id: UUID
    seat_id: int
    seat: str
    price_paise: int
    expires_at: datetime


class OrderIn(BaseModel):
    hold_id: UUID
    card_token: str = Field(
        default="tok_visa", max_length=100, description='"tok_decline" is always declined')


# --- pages and health -----------------------------------------------------
@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(INDEX_HTML)


@app.get("/health", tags=["system"])
async def health(request: Request):
    await request.app.state.pool.fetchval("SELECT 1")
    return {"status": "ok"}


@app.get("/metrics", include_in_schema=False)
def prometheus():
    if not settings.metrics_enabled:
        raise ApiError(404, "NOT_FOUND", "Metrics are turned off")
    return Response(metrics.render(), media_type="text/plain; version=0.0.4")


# --- accounts -------------------------------------------------------------
@app.post("/auth/register", status_code=201, tags=["accounts"], dependencies=[Depends(auth.limit_auth_by_ip)])
async def register(body: AccountIn, request: Request) -> TokenOut:
    return TokenOut(access_token=await auth.register(request.app.state.pool, body.username, body.password))


@app.post("/auth/login", tags=["accounts"], dependencies=[Depends(auth.limit_auth_by_ip)])
async def login(body: AccountIn, request: Request) -> TokenOut:
    await auth.limit_login_by_name(request, body.username)
    return TokenOut(access_token=await auth.login(request.app.state.pool, body.username, body.password))


# --- events ---------------------------------------------------------------
@app.post("/events", status_code=201, tags=["events"], dependencies=[Depends(auth.admin_only)])
async def add_event(body: EventIn, request: Request):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        event_id = await create_event(conn, body.name, body.seats, body.price_paise, body.queue_rate)
    return {"event_id": event_id, **body.model_dump()}


@app.get("/events", tags=["events"])
async def list_events(request: Request):
    rows = await request.app.state.pool.fetch(
        "SELECT id AS event_id, name, queue_rate FROM events ORDER BY id DESC LIMIT 50")
    return [dict(row) for row in rows]


@app.get("/events/{event_id}/availability", tags=["events"])
async def availability(event_id: int, request: Request):
    """Free seat count, served from Redis and at most one second old."""
    cache, pool = request.app.state.cache, request.app.state.pool
    count = await cache.get_available(event_id)
    if count is None:
        count = await pool.fetchval(
            """SELECT count(s.id) FILTER (WHERE s.status = 'AVAILABLE'
                                             OR (s.status = 'HELD' AND s.hold_expires_at <= now()))
                 FROM events e LEFT JOIN seats s ON s.event_id = e.id WHERE e.id = $1 GROUP BY e.id""",
            event_id,
        )
        if count is None:
            raise ApiError(404, "EVENT_NOT_FOUND", "No such event")
        await cache.set_available(event_id, count)
    return {"event_id": event_id, "available": count}


@app.get("/events/{event_id}/seats", tags=["events"])
async def list_seats(event_id: int, request: Request) -> Response:
    """Every seat and its status, at most one second old."""
    cache = request.app.state.cache
    body = await cache.get_seat_map(event_id)
    if body is None:
        rows = await request.app.state.pool.fetch(
            """SELECT id AS seat_id, label AS seat, price_paise,
                      CASE WHEN status = 'HELD' AND hold_expires_at <= now() THEN 'AVAILABLE' ELSE status END AS status
                 FROM seats WHERE event_id = $1 ORDER BY id""",
            event_id,
        )
        if not rows:
            raise ApiError(404, "EVENT_NOT_FOUND", "No such event")
        body = json.dumps([dict(row) for row in rows])
        await cache.set_seat_map(event_id, body)
    return Response(body, media_type="application/json")


@app.get("/events/{event_id}/audit", tags=["events"])
async def audit(event_id: int, request: Request):
    """Counts read straight from Postgres, to prove nothing was oversold or overcharged."""
    row = await request.app.state.pool.fetchrow(
        """SELECT (SELECT count(*) FROM seats WHERE event_id = $1) AS seats,
                  (SELECT count(*) FROM seats WHERE event_id = $1 AND status = 'BOOKED') AS booked_seats,
                  count(o.id) FILTER (WHERE o.status = 'CONFIRMED') AS confirmed_orders,
                  count(DISTINCT o.seat_id) FILTER (WHERE o.status = 'CONFIRMED') AS distinct_seats_sold,
                  count(c.order_id) FILTER (WHERE c.status = 'CAPTURED') AS captured_charges
             FROM seats s JOIN orders o ON o.seat_id = s.id
             LEFT JOIN mock_charges c ON c.order_id = o.id
            WHERE s.event_id = $1""",
        event_id,
    )
    return dict(row)


# --- waiting room ---------------------------------------------------------
@app.post("/events/{event_id}/queue", tags=["waiting room"])
async def join_queue(event_id: int, user_id: UserId, request: Request):
    """Take a place in line. Asking again keeps the same place."""
    return await queue.position(request.app.state.pool, request.app.state.cache, event_id, user_id, join=True)


@app.get("/events/{event_id}/queue", tags=["waiting room"])
async def queue_position(event_id: int, user_id: UserId, request: Request):
    return await queue.position(request.app.state.pool, request.app.state.cache, event_id, user_id, join=False)


# --- booking --------------------------------------------------------------
@app.post("/events/{event_id}/holds", status_code=201, tags=["booking"])
async def create_hold(event_id: int, body: HoldIn, user_id: LimitedUserId, request: Request) -> HoldOut:
    pool, cache = request.app.state.pool, request.app.state.cache
    try:
        await queue.require_admission(pool, cache, event_id, user_id)
        if body.seat_id is None:
            row = await holds.hold_any_seat(pool, cache, event_id, user_id)
        else:
            row = await holds.hold_seat(pool, cache, event_id, body.seat_id, user_id)
    except ApiError as exc:
        metrics.holds_total.labels(exc.body["error"].lower()).inc()
        raise
    metrics.holds_total.labels("held").inc()
    return HoldOut(hold_id=row["hold_id"], seat_id=row["id"], seat=row["label"],
                   price_paise=row["price_paise"], expires_at=row["hold_expires_at"])


@app.delete("/holds/{hold_id}", status_code=204, tags=["booking"])
async def delete_hold(hold_id: UUID, user_id: LimitedUserId, request: Request) -> Response:
    await holds.release_hold(request.app.state.pool, request.app.state.cache, hold_id, user_id)
    return Response(status_code=204)


@app.post("/orders", status_code=201, tags=["booking"])
async def create_order(body: OrderIn, user_id: LimitedUserId, key: IdempotencyKey, request: Request) -> JSONResponse:
    state = request.app.state
    (code, content), replayed = await orders.checkout(
        state.pool, state.cache, state.gateway, user_id, key, body.hold_id, body.card_token)
    return JSONResponse(content, code, headers={"Idempotent-Replayed": "true"} if replayed else None)


@app.get("/me/seats", tags=["booking"])
async def my_seats(event_id: int, user_id: UserId, request: Request):
    rows = await request.app.state.pool.fetch(
        """SELECT id AS seat_id, label AS seat, price_paise, status, hold_id::text, hold_expires_at AS expires_at,
                  EXTRACT(EPOCH FROM hold_expires_at - clock_timestamp())::float AS seconds_left
             FROM seats WHERE event_id = $1 AND held_by = $2
              AND (status = 'BOOKED' OR hold_expires_at > clock_timestamp()) ORDER BY id""",
        event_id, user_id,
    )
    return [dict(row) for row in rows]
