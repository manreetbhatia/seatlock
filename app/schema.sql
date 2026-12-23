CREATE TABLE IF NOT EXISTS users (
    id             UUID PRIMARY KEY,
    username       TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    role           TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS events (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name        TEXT        NOT NULL,
    -- Buyers let in per second by the waiting room. NULL means no waiting room.
    queue_rate  INT CHECK (queue_rate > 0),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS seats (
    id               BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id         BIGINT NOT NULL REFERENCES events(id),
    label            TEXT   NOT NULL,
    price_paise      INT    NOT NULL CHECK (price_paise >= 0),
    status           TEXT   NOT NULL DEFAULT 'AVAILABLE'
                     CHECK (status IN ('AVAILABLE', 'HELD', 'BOOKED')),
    hold_id          UUID,
    held_by          TEXT,
    hold_expires_at  TIMESTAMPTZ,
    UNIQUE (event_id, label),
    -- A HELD seat always says who holds it and until when.
    CHECK (status <> 'HELD' OR (hold_id IS NOT NULL AND held_by IS NOT NULL
                                AND hold_expires_at IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS seats_open_idx    ON seats (event_id, id) WHERE status <> 'BOOKED';
CREATE INDEX IF NOT EXISTS seats_expiry_idx  ON seats (hold_expires_at) WHERE status = 'HELD';
CREATE UNIQUE INDEX IF NOT EXISTS seats_hold_idx ON seats (hold_id);
CREATE INDEX IF NOT EXISTS seats_owner_idx   ON seats (held_by, event_id) WHERE status <> 'AVAILABLE';

CREATE TABLE IF NOT EXISTS orders (
    id               UUID PRIMARY KEY,
    user_id          TEXT   NOT NULL,
    seat_id          BIGINT NOT NULL REFERENCES seats(id),
    hold_id          UUID   NOT NULL,
    idempotency_key  TEXT   NOT NULL,
    amount_paise     INT    NOT NULL,
    status           TEXT   NOT NULL DEFAULT 'PENDING'
                     CHECK (status IN ('PENDING', 'CONFIRMED', 'FAILED', 'REFUND_DUE', 'REFUNDED')),
    -- When the worker may step in and finish the order from the gateway's records.
    settle_after     TIMESTAMPTZ NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, idempotency_key)
);
-- Safety nets. Even if the application code had a locking bug, Postgres would
-- refuse a second confirmed order for a seat, or two live payments for a hold.
CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_order_per_seat
    ON orders (seat_id) WHERE status = 'CONFIRMED';
CREATE UNIQUE INDEX IF NOT EXISTS one_live_order_per_hold
    ON orders (hold_id) WHERE status IN ('PENDING', 'CONFIRMED');
CREATE INDEX IF NOT EXISTS orders_unsettled_idx
    ON orders (created_at) WHERE status IN ('PENDING', 'REFUND_DUE');

CREATE TABLE IF NOT EXISTS idempotency_keys (
    user_id        TEXT NOT NULL,
    key            TEXT NOT NULL,
    request_hash   TEXT NOT NULL,
    locked_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    response_code  INT,     -- NULL while the first request is still running
    response_body  JSONB,
    PRIMARY KEY (user_id, key)
);

-- Stands in for the payment company's own database (see app/payments.py).
-- The booking code never joins to it; it only goes through the gateway class.
CREATE TABLE IF NOT EXISTS mock_charges (
    order_id         UUID PRIMARY KEY,
    amount_paise     INT  NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('CAPTURED', 'DECLINED', 'REFUNDED')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
