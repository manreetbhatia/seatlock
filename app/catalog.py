"""Titles (movies, concerts...) and their shows.

The demo programme is invented. The worker keeps three days of shows on sale, so
the public site always has something to book.
"""
from datetime import UTC, datetime, time, timedelta, timezone

import asyncpg

IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving time
DAYS_ON_SALE = 3

# Best seats first: (tier, price in paise, rows, seats in a row)
CINEMA = [("Recliner", 65000, 1, 10), ("Prime", 38000, 4, 14), ("Classic", 22000, 2, 14)]
ARENA = [("Front Stage", 299900, 2, 12), ("Gold", 149900, 3, 14), ("Silver", 79900, 3, 14)]
CLUB = [("Front Row", 79900, 1, 10), ("Regular", 49900, 4, 10)]

SCREENS = ["Galaxy Cinemas, Andheri", "Regal Talkies, Bandra"]
MOVIE_TIMES = [time(11, 15), time(16, 30), time(21, 45)]

# slug, name, category, language, genre, certificate, minutes, about, venues, times, layout, waiting room rate
PROGRAMME = [
    ("monsoon-express", "Monsoon Express", "Movies", "Hindi", "Thriller", "UA 13+", 142,
     ("Eleven strangers board the last train out of Mumbai before the tracks flood. By Ratnagiri, one of them "
      "is missing, and nobody will say who saw them last."), SCREENS, MOVIE_TIMES, CINEMA, None),
    ("the-last-orbit", "The Last Orbit", "Movies", "English", "Sci-fi", "UA 7+", 128,
     "A retired engineer has one night to guide a failing station home, using a radio she built as a student.",
     SCREENS, MOVIE_TIMES, CINEMA, None),
    ("chai-at-six", "Chai at Six", "Movies", "Hindi", "Romance", "U", 117,
     "Two rival tea stalls, one street corner, and a wedding that needs four hundred cups by sunset.",
     SCREENS[:1], MOVIE_TIMES, CINEMA, None),
    ("indie-sky-live", "Indie Sky Live", "Concerts", "Hindi, English", "Indie", "All ages", 180,
     "Six bands, one open-air stage and a very loud sunset. Entry opens in turns through the waiting room.",
     ["Harbour Grounds, Mumbai"], [time(18, 0)], ARENA, 5),
    ("mic-drop-monday", "Mic Drop Nights", "Comedy", "Hinglish", "Stand-up", "18+", 90,
     "Five comics, seven minutes each, and an audience that is allowed to vote them off.",
     ["The Back Room, Khar"], [time(19, 30), time(22, 0)], CLUB, None),
    ("city-smash-final", "City Smash Final", "Sports", "All", "Badminton", "All ages", 150,
     "The two best club sides in the city meet for the title. Best of five, and no love lost.",
     ["Shivaji Indoor Arena"], [time(17, 0)], ARENA, None),
]


async def _add_show(conn, title_id, name, venue, starts_at, layout, queue_rate) -> None:
    event_id = await conn.fetchval(
        """INSERT INTO events (name, title_id, venue, starts_at, queue_rate) VALUES ($1, $2, $3, $4, $5)
           ON CONFLICT DO NOTHING RETURNING id""",
        name, title_id, venue, starts_at, queue_rate,
    )
    if event_id is None:
        return  # already on sale
    seats, row = [], 0
    for tier, price, rows, width in layout:
        for _ in range(rows):
            seats += [(event_id, f"{chr(65 + row)}{n}", price, tier) for n in range(1, width + 1)]
            row += 1
    await conn.executemany("INSERT INTO seats (event_id, label, price_paise, tier) VALUES ($1, $2, $3, $4)", seats)


async def ensure_programme(pool: asyncpg.Pool, now: datetime | None = None) -> None:
    """Create any missing titles and shows. Safe to run often, from many processes."""
    now = now or datetime.now(UTC)
    today = now.astimezone(IST).date()
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(727002)")
        for slug, name, category, language, genre, cert, minutes, about, venues, times, layout, rate in PROGRAMME:
            title_id = await conn.fetchval(
                """INSERT INTO titles (slug, name, category, language, genre, certificate, minutes, about)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                   ON CONFLICT (slug) DO UPDATE SET name = $2, category = $3, language = $4, genre = $5,
                                                    certificate = $6, minutes = $7, about = $8
                   RETURNING id""",
                slug, name, category, language, genre, cert, minutes, about,
            )
            for day in range(DAYS_ON_SALE + 1):  # one spare, so late evening still offers three days
                for venue in venues:
                    for at in times:
                        starts_at = datetime.combine(today + timedelta(days=day), at, IST)
                        if starts_at > now:
                            await _add_show(conn, title_id, name, venue, starts_at, layout, rate)


async def list_titles(pool: asyncpg.Pool) -> list[dict]:
    rows = await pool.fetch(
        """SELECT t.slug, t.name, t.category, t.language, t.genre, t.certificate, t.minutes,
                  min(p.low) AS price_from_paise, COALESCE(sum(b.sold), 0)::int AS booked_24h
             FROM titles t
             JOIN events e ON e.title_id = t.id AND e.starts_at > now()
             JOIN LATERAL (SELECT min(price_paise) AS low FROM seats WHERE event_id = e.id) p ON true
             LEFT JOIN LATERAL (
                  SELECT count(*) AS sold FROM orders o JOIN order_seats os ON os.order_id = o.id
                   WHERE o.event_id = e.id AND o.status = 'CONFIRMED' AND o.updated_at > now() - interval '24 hours'
             ) b ON true
            GROUP BY t.id ORDER BY t.id""")
    return [dict(row) for row in rows]


async def get_title(pool: asyncpg.Pool, slug: str) -> dict | None:
    title = await pool.fetchrow(
        "SELECT id, slug, name, category, language, genre, certificate, minutes, about FROM titles WHERE slug = $1", slug)
    if title is None:
        return None
    shows = await pool.fetch(
        """SELECT e.id AS event_id, e.venue, e.starts_at, e.queue_rate IS NOT NULL AS has_queue,
                  count(*) AS seats, min(s.price_paise) AS price_from_paise,
                  count(*) FILTER (WHERE s.status = 'AVAILABLE'
                                      OR (s.status = 'HELD' AND s.hold_expires_at <= now())) AS available
             FROM events e JOIN seats s ON s.event_id = e.id
            WHERE e.title_id = $1 AND e.starts_at > now() GROUP BY e.id ORDER BY e.starts_at, e.venue""",
        title["id"])
    result = dict(title)
    del result["id"]
    return {**result, "shows": [{**dict(s), "starts_at": s["starts_at"].isoformat()} for s in shows]}


async def get_show(pool: asyncpg.Pool, event_id: int) -> dict | None:
    row = await pool.fetchrow(
        """SELECT e.id AS event_id, e.name, e.venue, e.starts_at, e.queue_rate, t.slug, t.category, t.certificate,
                  t.language FROM events e LEFT JOIN titles t ON t.id = e.title_id WHERE e.id = $1""", event_id)
    return row and dict(row)
