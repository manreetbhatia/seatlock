"""Accounts, login tokens and rate limits."""
import asyncio
import time
from typing import Annotated
from uuid import uuid4

import asyncpg
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import metrics
from app.config import settings
from app.errors import ApiError

# OWASP's recommended Argon2id settings: 19 MiB, 2 passes.
hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
# Hashing is slow on purpose. It runs in threads so it cannot freeze the event
# loop, and only two at a time so a login flood cannot use up the memory.
_hash_slots = asyncio.Semaphore(2)
_DUMMY_HASH = hasher.hash("nobody has this password")

bearer = HTTPBearer(auto_error=False, description="Token from /auth/login")


async def _in_thread(function, *args):
    async with _hash_slots:
        return await asyncio.to_thread(function, *args)


def _verify(password_hash: str, password: str) -> bool:
    try:
        return hasher.verify(password_hash, password)
    except VerificationError:
        return False


def make_token(user_id: str, role: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": user_id, "role": role, "iat": now, "exp": now + settings.token_ttl_s},
        settings.jwt_secret, algorithm="HS256",
    )


async def register(pool: asyncpg.Pool, username: str, password: str, role: str = "user") -> str:
    password_hash = await _in_thread(hasher.hash, password)
    try:
        user_id = await pool.fetchval(
            "INSERT INTO users (id, username, password_hash, role) VALUES ($1, $2, $3, $4) RETURNING id::text",
            uuid4(), username.lower(), password_hash, role,
        )
    except asyncpg.UniqueViolationError:
        raise ApiError(409, "USERNAME_TAKEN", "That username is taken") from None
    return make_token(user_id, role)


async def login(pool: asyncpg.Pool, username: str, password: str) -> str:
    user = await pool.fetchrow(
        "SELECT id::text, password_hash, role FROM users WHERE username = $1", username.lower()
    )
    # Check a dummy hash for unknown names, so timing does not reveal who has an account.
    ok = await _in_thread(_verify, user["password_hash"] if user else _DUMMY_HASH, password)
    if not (user and ok):
        raise ApiError(401, "BAD_LOGIN", "Wrong username or password")
    return make_token(user["id"], user["role"])


async def ensure_admin(pool: asyncpg.Pool) -> None:
    """Create the admin account, or reset its password, from the environment."""
    if settings.admin_password:
        password_hash = await _in_thread(hasher.hash, settings.admin_password)
        await pool.execute(
            """INSERT INTO users (id, username, password_hash, role) VALUES ($1, $2, $3, 'admin')
               ON CONFLICT (username) DO UPDATE SET password_hash = $3, role = 'admin'""",
            uuid4(), settings.admin_username.lower(), password_hash,
        )


# --- FastAPI dependencies -------------------------------------------------
def _claims(credentials: HTTPAuthorizationCredentials | None) -> dict:
    if credentials is None:
        raise ApiError(401, "LOGIN_REQUIRED", "Please log in", {"WWW-Authenticate": "Bearer"})
    try:
        return jwt.decode(
            credentials.credentials, settings.jwt_secret, algorithms=["HS256"],
            options={"require": ["sub", "exp"]},
        )
    except jwt.InvalidTokenError:
        raise ApiError(401, "BAD_TOKEN", "Your login has expired. Please log in again.",
                       {"WWW-Authenticate": "Bearer"}) from None


Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]


async def _limit(request: Request, name: str, rate: float, burst: int) -> None:
    if not settings.rate_limit_enabled:
        return
    wait = await request.app.state.cache.seconds_until_allowed(name, rate, burst)
    if wait:
        metrics.rate_limited.labels(name.split(":")[0]).inc()
        raise ApiError(429, "TOO_MANY_REQUESTS", f"Slow down. Try again in {wait} s.", {"Retry-After": str(wait)})


async def current_user(credentials: Credentials) -> str:
    return _claims(credentials)["sub"]


async def limited_user(request: Request, credentials: Credentials) -> str:
    """The logged-in user, limited to bursts of 10 requests and 2 per second after that."""
    user_id = _claims(credentials)["sub"]
    await _limit(request, f"user:{user_id}", rate=2, burst=10)
    return user_id


async def admin_only(credentials: Credentials) -> None:
    if _claims(credentials).get("role") != "admin":
        raise ApiError(403, "ADMIN_ONLY", "Only an admin can do this")


async def limit_auth_by_ip(request: Request) -> None:
    ip = request.headers.get(settings.client_ip_header) if settings.client_ip_header else None
    await _limit(request, f"ip:{ip or request.client.host}", rate=0.5, burst=20)


async def limit_login_by_name(request: Request, username: str) -> None:
    """Slows down password guessing that comes from many addresses."""
    await _limit(request, f"login:{username.lower()}", rate=0.2, burst=10)
