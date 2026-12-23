"""HTTP API. Run with: python -m app.serve"""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import auth, catalog, holds, metrics, orders, queue, worker
from app.cache import Cache
from app.config import settings
from app.db import create_event, create_pool
from app.errors import ApiError
from app.live import LiveHub
from app.payments import MockGateway

STATIC = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.check()
    state = app.state
    state.pool = await create_pool()
    state.cache = Cache()
    state.gateway = MockGateway(state.pool)
    await auth.ensure_admin(state.pool)
    if settings.seed_demo:
        await catalog.ensure_programme(state.pool)
    # Free hosting plans have no separate worker, so it can run inside the API.
    background = settings.run_worker_in_api and asyncio.create_task(
        worker.run(state.pool, state.cache, state.gateway, gauges=False))
    state.live = LiveHub(state.cache)
    state.live.start()
    yield
    await state.live.stop()
    if background:
        background.cancel()
    await state.cache.close()
    await state.pool.close()


app = FastAPI(
    title="SeatLock", lifespan=lifespan,
    description="A ticket booking API that never sells a seat twice or charges a buyer twice.",
)
app.add_middleware(metrics.MetricsMiddleware)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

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
    seat_ids: list[int] | None = Field(
        default=None, min_length=1, max_length=20, description="The seats you want. All of them are held, or none")
    count: int = Field(default=1, ge=1, le=20, description="Without seat_ids: how many of the first free seats to hold")


class HeldSeat(BaseModel):
    seat_id: int
    seat: str
    tier: str
    price_paise: int


class HoldOut(BaseModel):
    hold_id: UUID
    seats: list[HeldSeat]
    total_paise: int
    expires_at: datetime
    seconds_left: float


class OrderIn(BaseModel):
    hold_id: UUID
    card_token: str = Field(
        default="tok_visa", max_length=100, description='"tok_decline" is always declined')


# --- pages and health -----------------------------------------------------
@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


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


# --- titles and shows -----------------------------------------------------
def _json(body: str | None, missing: str) -> Response:
    if body is None:
        raise ApiError(404, "NOT_FOUND", missing)
    return Response(body, media_type="application/json")


@app.get("/titles", tags=["titles"])
async def list_titles(request: Request) -> Response:
    """Movies, concerts and more with upcoming shows."""
    state = request.app.state
    return _json(await state.cache.cached("titles", 5, lambda: catalog.list_titles(state.pool)), "")


@app.get("/titles/{slug}", tags=["titles"])
async def get_title(slug: str, request: Request) -> Response:
    """One title with its shows and how many seats each has left (at most 2 seconds old)."""
    state = request.app.state
    if len(slug) > 100:
        raise ApiError(404, "NOT_FOUND", "No such title")
    return _json(await state.cache.cached(f"title:{slug}", 2, lambda: catalog.get_title(state.pool, slug)),
                 "No such title")


@app.get("/events/{event_id}", tags=["events"])
async def get_event(event_id: int, request: Request):
    show = await catalog.get_show(request.app.state.pool, event_id)
    if show is None:
        raise ApiError(404, "EVENT_NOT_FOUND", "No such event")
    return {**show, "max_seats": settings.max_seats_per_user}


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
    async def load():
        rows = await request.app.state.pool.fetch(
            """SELECT id AS seat_id, label AS seat, tier, price_paise,
                      CASE WHEN status = 'HELD' AND hold_expires_at <= now() THEN 'AVAILABLE' ELSE status END AS status
                 FROM seats WHERE event_id = $1 ORDER BY id""",
            event_id,
        )
        return [dict(row) for row in rows] or None
    return _json(await request.app.state.cache.cached(f"seats:{event_id}", 1, load), "No such event")


@app.websocket("/events/{event_id}/live")
async def live_seats(socket: WebSocket, event_id: int):
    """Pushes {"seats": {id: status}} and {"viewers": n} as they change."""
    await socket.app.state.live.serve(socket, event_id)


@app.get("/events/{event_id}/audit", tags=["events"])
async def audit(event_id: int, request: Request):
    """Counts read straight from Postgres, to prove nothing was oversold or overcharged."""
    row = await request.app.state.pool.fetchrow(
        """SELECT (SELECT count(*) FROM seats WHERE event_id = $1) AS seats,
                  (SELECT count(*) FROM seats WHERE event_id = $1 AND status = 'BOOKED') AS booked_seats,
                  count(DISTINCT o.id) FILTER (WHERE o.status = 'CONFIRMED') AS confirmed_orders,
                  count(DISTINCT os.seat_id) FILTER (WHERE os.confirmed) AS distinct_seats_sold,
                  count(DISTINCT c.order_id) FILTER (WHERE c.status = 'CAPTURED') AS captured_charges
             FROM orders o JOIN order_seats os ON os.order_id = o.id
             LEFT JOIN mock_charges c ON c.order_id = o.id
            WHERE o.event_id = $1""",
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
        await queue.require_open(pool, cache, event_id, user_id)
        if body.seat_ids:
            hold = await holds.hold_seats(pool, cache, event_id, body.seat_ids, user_id)
        else:
            hold = await holds.hold_best_seats(pool, cache, event_id, body.count, user_id)
    except ApiError as exc:
        metrics.holds_total.labels(exc.body["error"].lower()).inc()
        raise
    metrics.holds_total.labels("held").inc()
    return HoldOut(**hold)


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


@app.get("/holds/{hold_id}", tags=["booking"])
async def get_hold(hold_id: UUID, user_id: UserId, request: Request):
    """A hold you still have, so the payment page survives a refresh."""
    rows = await request.app.state.pool.fetch(
        """SELECT id AS seat_id, event_id, label AS seat, tier, price_paise,
                  EXTRACT(EPOCH FROM hold_expires_at - clock_timestamp())::float AS seconds_left
             FROM seats WHERE hold_id = $1 AND held_by = $2 AND status = 'HELD'
              AND hold_expires_at > clock_timestamp() ORDER BY id""",
        hold_id, user_id,
    )
    if not rows:
        raise ApiError(404, "HOLD_EXPIRED", "Your time ran out, so the seats went back on sale")
    return {
        "hold_id": hold_id, "event_id": rows[0]["event_id"], "seconds_left": rows[0]["seconds_left"],
        "seats": [{k: row[k] for k in ("seat_id", "seat", "tier", "price_paise")} for row in rows],
        "total_paise": sum(row["price_paise"] for row in rows),
    }


@app.get("/me/bookings", tags=["booking"])
async def my_bookings(user_id: UserId, request: Request, event_id: int | None = None):
    rows = await request.app.state.pool.fetch(
        """SELECT o.id AS order_id, o.event_id, o.amount_paise, o.updated_at AS booked_at,
                  e.name, e.venue, e.starts_at, t.slug, t.certificate, t.language,
                  array_agg(s.label ORDER BY s.id) AS seats, array_agg(DISTINCT s.tier) AS tiers
             FROM orders o JOIN events e ON e.id = o.event_id LEFT JOIN titles t ON t.id = e.title_id
             JOIN order_seats os ON os.order_id = o.id JOIN seats s ON s.id = os.seat_id
            WHERE o.user_id = $1 AND o.status = 'CONFIRMED' AND ($2::bigint IS NULL OR o.event_id = $2)
            GROUP BY o.id, e.id, t.id ORDER BY o.updated_at DESC LIMIT 50""",
        user_id, event_id,
    )
    return [{**dict(row), "booking_code": str(row["order_id"])[:8].upper()} for row in rows]
