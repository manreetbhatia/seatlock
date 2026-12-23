# SeatLock

[![CI](https://github.com/manreetbhatia/seatlock/actions/workflows/ci.yml/badge.svg)](https://github.com/manreetbhatia/seatlock/actions/workflows/ci.yml)

A movie and event booking site with a live seat map. It never sells a seat twice or
charges a buyer twice, even when thousands of people click at the same moment.

**[Watch the demo video](https://cdn.jsdelivr.net/gh/manreetbhatia/seatlock@main/docs/demo.mp4)** (about a minute, no sound)

**[Live demo](https://seatlock-3npx.onrender.com)** (free hosting, so the first visit can take about a minute to wake up)

**Stack:** Python, FastAPI, WebSockets, PostgreSQL, Redis, Docker, Prometheus, Grafana, k6, GitHub Actions

**Result:** 2,000 users compete for 50 seats, and every run ends with exactly 50
bookings and 50 charges. See the [load test results](#load-test-results).

Two buyers want the same two seats. One gets them, and the other is told at once:

[![Two buyers going for the same seats](docs/demo.gif)](https://cdn.jsdelivr.net/gh/manreetbhatia/seatlock@main/docs/demo.mp4)

![Home page](docs/home.png)

![Live seat map](docs/seat-map.png)

The shows are invented, and the posters were drawn for this project.

## Architecture

```mermaid
flowchart LR
    U[Browser / k6] <-->|"HTTP and WebSocket"| API[FastAPI<br/>4 processes]
    API -->|"1. rate limit, waiting room,<br/>seat holds"| R[(Redis)]
    R -.->|"live seat changes<br/>(pub/sub)"| API
    API -->|"2. SELECT ... FOR UPDATE"| PG[(PostgreSQL<br/>source of truth)]
    API -->|"3. pay, once per order"| PAY[Simulated<br/>payment gateway]
    W[Background worker] -->|release expired holds,<br/>finish crashed orders| PG
    W --> R
    W --> PAY
    P[Prometheus + Grafana] -->|metrics| API
    P --> W
```

A seat moves `AVAILABLE → HELD → BOOKED`, or back to `AVAILABLE` when the
5-minute hold runs out.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant R as Redis
    participant P as Postgres
    participant M as Payment gateway
    C->>A: POST /events/1/holds {seat_ids}
    A->>R: Take every seat's key, or none (5 min)
    Note over A,R: Any key taken? Reply 409
    A->>P: Lock rows in id order, check, set HELD
    A-->>C: 201 hold_id
    C->>A: POST /orders + Idempotency-Key
    A->>P: Claim key, lock seats, create PENDING order
    A->>M: Charge (no database lock held)
    A->>P: Set BOOKED + CONFIRMED + save response
    A-->>C: 201 order
    C->>A: Same request again (bad Wi-Fi)
    A-->>C: 201, same saved response, no second charge
```

## Run it

You need Docker, and [k6](https://grafana.com/docs/k6/latest/set-up/install-k6/) for the load test.

```bash
docker compose --profile full up -d --build --wait
```

| Address | What it is |
|---|---|
| http://localhost:8000 | The site. Open the same show in two windows and fight over a seat |
| http://localhost:8000/docs | Interactive API docs |
| http://localhost:3000/d/seatlock | Live Grafana dashboard |

Keep the dashboard open while the load test runs:

```bash
k6 run loadtest/ticket_rush.js                 # 2,000 users in 5 seconds
k6 run -e SPREAD_S=0 loadtest/ticket_rush.js   # 2,000 users at the same instant
```

To stop, run `docker compose --profile full down`. Add `-v` to delete the data too.

### Develop and test

```bash
python -m venv .venv                 # Python 3.11 or newer
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
docker compose --profile full stop api worker   # if they are running
docker compose up -d --wait          # just Postgres and Redis

pytest                               # 39 tests: races, retries, crashes, refunds, live updates, migration
python -m scripts.race_demo          # see the double-booking bug, then three fixes
python -m app.serve                  # the API, in one terminal
python -m app.worker                 # the worker, in another
```

## API

| Request | Purpose |
|---|---|
| `POST /auth/register`, `POST /auth/login` | Get a login token |
| `POST /events` | Create an event (admin only; set `ADMIN_PASSWORD` to create the admin) |
| `GET /titles`, `GET /titles/{slug}` | What is on, and its shows with seats left |
| `GET /events/{id}/seats` | Every seat of one show with its status |
| `WebSocket /events/{id}/live` | Seat changes and viewer count, pushed as they happen |
| `GET /events/{id}/availability` | Free seat count, cached for 1 second |
| `POST /events/{id}/queue` | Join the waiting room, or see your place |
| `POST /events/{id}/holds` | Hold all of `seat_ids`, or the first `count` free seats |
| `GET`, `DELETE /holds/{hold_id}` | See a hold, or give it back |
| `POST /orders` | Pay for a hold. Needs an `Idempotency-Key` header |
| `GET /me/bookings` | Your tickets |
| `GET /events/{id}/audit` | Seats sold against orders and charges |

## How each problem is solved

### Double booking
Three layers, each of which works without the one before it:

1. **Redis keys with a time limit** ([cache.py](app/cache.py)). One buyer creates the keys; everyone
   else is turned away without using a database connection. For one seat this is `SET NX EX`; a
   small Lua script does the same for a group in one atomic step.
2. **Postgres row lock.** `SELECT ... FOR UPDATE` makes "check, then update" atomic.
   Buyers who want any seat use `SKIP LOCKED`, which steps over seats that are being
   taken instead of queueing for them.
3. **A partial unique index** ([002](app/migrations/002_shows_and_group_bookings.sql)) allows one confirmed sale
   per seat, so even a bug in the code above could not sell a seat twice.

### Booking seats together
Friends want all four seats or none. Every seat of a group is locked in one transaction, always in
id order. Without that order, one buyer locking A1 then A2 and another locking A2 then A1 would
each wait for the other forever (a deadlock).

### Live updates
Every booking is published to Redis, each API process hears it, and passes it to the seat maps open
on that show ([live.py](app/live.py)). Redis sits in the middle because the buyer and the person
watching are usually connected to different processes.

- Changes are collected for 0.1 seconds and sent as one message. In a test with 400 people watching
  40 buyers take 80 seats, each watcher got about 6 messages instead of 160, and all 400 ended with
  the correct map.
- Live messages can get lost, so they are never trusted: browsers reload the full map now and then,
  and Postgres still decides who gets a seat. If the connection drops, the page checks every 2 seconds.
- Someone too slow to keep up is disconnected, so one bad connection cannot fill the memory.

### Double charging
- The first request inserts its `Idempotency-Key`; the primary key lets only one insert win.
  Retries get the saved response, or `409` while the first is still running.
- The saved response commits in the same transaction as the booking, so they cannot disagree.
- The order id identifies the payment at the gateway, so resuming after a crash or timeout
  never charges again.
- One live order per hold is allowed, which covers a double click that sends two different keys.

### Crashes
- **No lock is held during the payment call.** It is slow, and would tie up a database connection.
- That leaves a gap: the server can die after charging and before booking. The order stays
  `PENDING`, and the [worker](app/worker.py) asks the payment gateway what happened, then books or fails it.
- If the seat was lost in the meantime, the order becomes `REFUND_DUE` and the buyer is refunded.
- **If Redis goes down**, requests go to Postgres: slower, still correct.

### Expired holds
Postgres stores the expiry time, and an expired hold counts as free straight away. The worker
only tidies up, so a stopped worker does not block sales.

### Bots and hoarding
- **Token bucket rate limit** ([cache.py](app/cache.py)): bursts of 10 requests per user, then 2 per
  second. It is a Lua script, so parallel requests cannot slip past it. Logins are limited per
  address and per account.
- **At most 4 seats per user per event.** Counting seats and then holding one is itself a race: ten
  parallel requests could all count zero. A Postgres advisory lock per user and event makes that
  one user's requests take turns without slowing down anyone else.
- **Passwords** are hashed with Argon2id. Logins are signed tokens (JWT), so checking one needs no
  database query.

### Huge rushes: the waiting room
Create an event with `queue_rate` and buyers get a numbered place, are let in at that many per
second, and see how many people are ahead ([queue.py](app/queue.py)). The API refuses holds from
anyone whose turn has not come, so skipping the page does not help.

### Payments
Payments are simulated by [payments.py](app/payments.py): slow, sometimes declined, and with its own
record of charges. The booking code only calls `charge`, `lookup` and `refund`, so a real gateway
can replace it without touching the locking.

## Monitoring

![Grafana dashboard during a load test](docs/dashboard.png)

Prometheus collects request rates, response times, hold results, orders and refusals from every
API process, and seat counts from the worker.

## Load test results

2,000 users, 50 seats, every payment sent twice. Measured on a laptop (Apple M1 Pro, 10 cores,
16 GB) running k6 and the whole Docker stack together. All 8 runs ended with exactly 50 bookings
and 50 charges. These runs were made before live updates and group booking were added.

| Arrival pattern | Clean runs | Hold request median | p95 | p99 |
|---|---|---|---|---|
| Spread over 5 seconds | 3 of 3 | 1.4 to 1.6 ms | 4 to 26 ms | 12 to 118 ms |
| All at the same instant | 4 of 5 | 244 to 722 ms | 386 to 941 ms | 416 to 966 ms |

Times are from the clean runs, where the other 1,950 users all got a proper "sold out" answer. In
the fifth all-at-once run, Docker Desktop's port forwarder ran out of network ports and dropped
1,123 requests before they reached the API. Runs done back to back are the likely reason, so wait
about a minute between them.

`race_demo` on a 4-core Linux machine, 100 buyers for 1 seat: the naive version sold it
17 times. Row locking, optimistic locking and a single atomic `UPDATE` each sold it once.

## Design choices

| Choice | Why | Cost |
|---|---|---|
| Pessimistic locks, not optimistic | A hot seat has many writers, so optimistic retries would mostly fail | Buyers for one seat wait briefly in line |
| Postgres as the truth, Redis as a gate | Losing Redis cannot lose a booking | Two places to update; short TTLs heal any drift |
| Raw SQL (asyncpg), not an ORM | The locks are visible in the code | More SQL to write |
| `READ COMMITTED` plus explicit locks, not `SERIALIZABLE` | No retry loop for serialization failures | We must lock the right rows ourselves |
| Login tokens, not server sessions | No lookup per request, which matters in a rush | A token cannot be cancelled before it expires (12 hours) |
| Waiting room by rate, not by free slots | No tracking of who has finished | The rate must be chosen for each event |
| Rate limits and queue open up if Redis is down | An outage does not stop sales | No bot protection until it is back |
| Sold-out flag cached for 2 seconds | Most of the rush never reaches Postgres | A released seat can, rarely, stay hidden for up to 2 seconds |

## Put it online

[render.yaml](render.yaml) describes a free setup on [Render](https://render.com):

1. Sign in to Render with GitHub.
2. Choose **New > Blueprint** and pick this repository.
3. Open the service address when the build finishes.

On the free plan the site sleeps after 15 minutes without visitors and takes about a minute to
wake up, and the database [expires after 30 days](https://render.com/docs/free). The worker runs
inside the API there, because free plans have no separate workers.

## Limits
- Payments are simulated; no real gateway is connected.
- One Postgres and one Redis. To grow further, partition by event.
- Accounts have no email check or password reset, and one person can register twice.
- Database changes are numbered SQL files, applied once at startup. They only go forward.
