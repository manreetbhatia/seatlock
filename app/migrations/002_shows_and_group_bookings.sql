-- Movies, concerts and so on. One title has many shows (rows in events).
CREATE TABLE titles (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    slug         TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    category     TEXT NOT NULL,
    language     TEXT NOT NULL,
    genre        TEXT NOT NULL,
    certificate  TEXT NOT NULL,
    minutes      INT  NOT NULL,
    about        TEXT NOT NULL
);

ALTER TABLE events
    ADD COLUMN title_id   BIGINT REFERENCES titles(id),
    ADD COLUMN venue      TEXT,
    ADD COLUMN starts_at  TIMESTAMPTZ,
    ADD CONSTRAINT one_show_per_slot UNIQUE (title_id, venue, starts_at);

ALTER TABLE seats ADD COLUMN tier TEXT NOT NULL DEFAULT 'Standard';

-- One hold, and one order, can now cover several seats.
DROP INDEX seats_hold_idx;
CREATE INDEX seats_by_hold_idx ON seats (hold_id) WHERE hold_id IS NOT NULL;

CREATE TABLE order_seats (
    order_id   UUID    NOT NULL REFERENCES orders(id),
    seat_id    BIGINT  NOT NULL REFERENCES seats(id),
    confirmed  BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (order_id, seat_id)
);
INSERT INTO order_seats SELECT id, seat_id, status = 'CONFIRMED' FROM orders;

-- The same safety net as before: Postgres itself refuses to sell a seat twice.
CREATE UNIQUE INDEX one_confirmed_sale_per_seat ON order_seats (seat_id) WHERE confirmed;

ALTER TABLE orders ADD COLUMN event_id BIGINT REFERENCES events(id);
UPDATE orders o SET event_id = s.event_id FROM seats s WHERE s.id = o.seat_id;
ALTER TABLE orders ALTER COLUMN event_id SET NOT NULL;
ALTER TABLE orders DROP COLUMN seat_id;   -- also drops one_confirmed_order_per_seat
CREATE INDEX orders_by_event_idx ON orders (event_id, status);
CREATE INDEX orders_by_user_idx  ON orders (user_id, created_at DESC);
