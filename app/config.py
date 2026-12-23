"""Settings, read once from environment variables."""
import os
from dataclasses import dataclass, field

DEV_SECRET = "development-only-secret-do-not-deploy"


def env(name: str, default, cast=str):
    return field(default_factory=lambda: cast(os.getenv(name) or default))


def flag(value) -> bool:
    return str(value).lower() in ("1", "true", "yes")


@dataclass
class Settings:
    app_env: str = env("APP_ENV", "development")
    database_url: str = env("DATABASE_URL", "postgresql://tickets:tickets@localhost:5432/tickets")
    redis_url: str = env("REDIS_URL", "redis://localhost:6379/0")
    db_pool_size: int = env("DB_POOL_SIZE", 15, int)  # per API process
    redis_pool_size: int = env("REDIS_POOL_SIZE", 50, int)
    max_live_connections: int = env("MAX_LIVE_CONNECTIONS", 2000, int)  # open seat maps, per process

    # --- login and limits
    jwt_secret: str = env("JWT_SECRET", DEV_SECRET)
    token_ttl_s: int = env("TOKEN_TTL_S", 12 * 3600, int)
    admin_username: str = env("ADMIN_USERNAME", "admin")
    admin_password: str = env("ADMIN_PASSWORD", "")  # empty: no admin account is created
    max_seats_per_user: int = env("MAX_SEATS_PER_USER", 4, int)
    rate_limit_enabled: bool = env("RATE_LIMIT_ENABLED", "true", flag)
    # Behind a proxy, the header it sets with the real client address. Leave empty
    # otherwise: a client could write anything there and dodge the limit.
    client_ip_header: str = env("CLIENT_IP_HEADER", "")

    # --- holds and payments
    hold_ttl_s: int = env("HOLD_TTL_S", 300, int)
    payment_timeout_s: float = env("PAYMENT_TIMEOUT_S", 10, float)
    # An unfinished request older than this is treated as crashed.
    # Must be longer than payment_timeout_s.
    stale_after_s: int = env("STALE_AFTER_S", 30, int)
    max_payment_attempts: int = env("MAX_PAYMENT_ATTEMPTS", 5, int)  # per hold
    mock_latency_s: float = env("PAYMENT_LATENCY_S", 0.1, float)

    # --- background worker and demo
    worker_interval_s: float = env("WORKER_INTERVAL_S", 1, float)
    run_worker_in_api: bool = env("RUN_WORKER_IN_API", "false", flag)
    seed_demo: bool = env("SEED_DEMO", "true", flag)
    metrics_enabled: bool = env("METRICS_ENABLED", "true", flag)

    def check(self) -> None:
        """Refuse to start with settings that would be unsafe on the internet."""
        if self.app_env != "development" and (self.jwt_secret == DEV_SECRET or len(self.jwt_secret) < 32):
            raise RuntimeError("Set JWT_SECRET to a random value of at least 32 characters")


settings = Settings()
