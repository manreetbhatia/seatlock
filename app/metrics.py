"""Prometheus metrics.

With several API processes, each one writes its numbers to files in
PROMETHEUS_MULTIPROC_DIR and /metrics adds them up. app/serve.py sets that up.
"""
import os
import time

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest
from prometheus_client.multiprocess import MultiProcessCollector

requests_total = Counter("http_requests_total", "HTTP requests", ["method", "route", "status"])
request_seconds = Histogram(
    "http_request_duration_seconds", "HTTP request time", ["route"],
    buckets=(0.002, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
holds_total = Counter("seat_holds_total", "Attempts to hold a seat", ["result"])
orders_total = Counter("orders_settled_total", "Orders by final result", ["result"])
rate_limited = Counter("rate_limited_total", "Requests refused by a rate limit", ["limit"])

# Set by the worker, which is a single process and serves its own /metrics.
seats_by_status = Gauge("seats", "Seats of the newest events", ["event", "status"], multiprocess_mode="mostrecent")
unsettled_orders = Gauge("unsettled_orders", "Orders not yet paid, failed or refunded", multiprocess_mode="mostrecent")
expired_holds = Counter("expired_holds_released_total", "Expired holds put back on sale")


class MetricsMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        status = 500
        start = time.perf_counter()

        async def watch(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, watch)
        finally:
            # The route pattern, not the real path: one time series per route,
            # not one per event id or per junk URL a bot tries.
            route = getattr(scope.get("route"), "path", "unmatched")
            requests_total.labels(scope["method"], route, status).inc()
            request_seconds.labels(route).observe(time.perf_counter() - start)


def render() -> bytes:
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        MultiProcessCollector(registry)
        return generate_latest(registry)
    return generate_latest()
