"""Live seat maps over WebSockets.

    booking code --PUBLISH--> Redis --> every API process --> its open seat maps

Redis is in the middle because the buyer and the person watching are usually
connected to different API processes.

Changes are collected for a tenth of a second and sent as one message. In a rush
with 1,000 watchers, 50 bookings would otherwise mean 50,000 separate messages.

A message can still get lost (a phone in a lift, a Redis restart), so this is a
convenience, not the truth: browsers also reload the full map now and then, and
Postgres decides who gets a seat.
"""
import asyncio
import json
import logging
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from redis.exceptions import RedisError

from app.cache import Cache
from app.config import settings

log = logging.getLogger(__name__)
FLUSH_EVERY_S = 0.1
COUNT_VIEWERS_EVERY_S = 2


class Viewer:
    def __init__(self) -> None:
        self.id = str(uuid4())
        # A short queue: someone too slow to read this many is disconnected, so
        # that one bad connection cannot fill up the server's memory.
        self.outbox: asyncio.Queue[str] = asyncio.Queue(maxsize=50)
        self.too_slow = asyncio.Event()


class LiveHub:
    def __init__(self, cache: Cache):
        self._cache = cache
        self._viewers: dict[int, set[Viewer]] = {}
        self._pending: dict[int, dict[int, str]] = {}  # event -> seat -> newest status
        self._counts: dict[int, int] = {}
        self._tasks: list[asyncio.Task] = []

    def start(self) -> None:
        self._tasks = [asyncio.create_task(job()) for job in (self._listen, self._flush, self._count)]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _send(self, event_id: int, message: dict) -> None:
        text = json.dumps(message)
        for viewer in self._viewers.get(event_id, ()):
            try:
                viewer.outbox.put_nowait(text)
            except asyncio.QueueFull:
                viewer.too_slow.set()

    async def _listen(self) -> None:
        while True:
            try:
                async with self._cache.redis.pubsub() as channel:
                    await channel.psubscribe("live:*")
                    while True:
                        message = await channel.get_message(ignore_subscribe_messages=True, timeout=1)
                        if message:
                            event_id = int(message["channel"].split(":")[1])
                            if event_id in self._viewers:
                                change = json.loads(message["data"])
                                self._pending.setdefault(event_id, {}).update(
                                    dict.fromkeys(change["ids"], change["status"]))
            except (RedisError, OSError) as exc:
                log.warning("Live updates paused, reconnecting: %r", exc)
                await asyncio.sleep(1)

    async def _flush(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_EVERY_S)
            pending, self._pending = self._pending, {}
            for event_id, seats in pending.items():
                self._send(event_id, {"seats": seats})

    async def _count(self) -> None:
        while True:
            for event_id, viewers in list(self._viewers.items()):
                count = await self._cache.count_viewers(event_id, [viewer.id for viewer in viewers])
                if count is not None and count != self._counts.get(event_id):
                    self._counts[event_id] = count
                    self._send(event_id, {"viewers": count})
            await asyncio.sleep(COUNT_VIEWERS_EVERY_S)

    async def serve(self, socket: WebSocket, event_id: int) -> None:
        if sum(map(len, self._viewers.values())) >= settings.max_live_connections:
            await socket.close(code=1013)  # "try again later"; the page falls back to polling
            return
        await socket.accept()
        viewer = Viewer()
        self._viewers.setdefault(event_id, set()).add(viewer)
        if event_id in self._counts:
            viewer.outbox.put_nowait(json.dumps({"viewers": self._counts[event_id]}))

        async def send():
            while True:
                await socket.send_text(await viewer.outbox.get())

        async def receive():  # browsers send nothing; this notices when they leave
            while True:
                await socket.receive_text()

        jobs = [asyncio.create_task(job) for job in (send(), receive(), viewer.too_slow.wait())]
        try:
            await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for job in jobs:
                job.cancel()
            results = await asyncio.gather(*jobs, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception) and not isinstance(result, (WebSocketDisconnect, RuntimeError)):
                    log.warning("Live connection ended: %r", result)
            self._viewers[event_id].discard(viewer)
            if not self._viewers[event_id]:
                del self._viewers[event_id]
                self._counts.pop(event_id, None)
            await self._cache.drop_viewer(event_id, viewer.id)
            if viewer.too_slow.is_set():
                await socket.close(code=1008)
