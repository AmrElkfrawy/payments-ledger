"""Admission control: at most POOL_SIZE requests inside the app at once; the rest wait their turn.

Why: FastAPI runs a request's sync steps (auth, endpoint, cleanup) as separate hops on a thread pool of 40, and a
request keeps its database connection between hops. Under load every thread ended up waiting for a connection
while every connection was held by a request waiting for a thread: nothing moved until the pool timed out
(30 s), and new arrivals refilled both sides. The load test showed it: p95 30.7 s, most scenarios finished nothing.

With no more requests inside than connections, an admitted request always gets a connection, and it never needs
more threads than exist. The waiting happens here, in the event loop, where it costs almost nothing.
"""

from anyio import Semaphore
from anyio.lowlevel import RunVar

from app.db import POOL_SIZE

_slots: RunVar[Semaphore] = RunVar("admission_slots")  # one per event loop, like anyio's own thread limiter


def _semaphore() -> Semaphore:
    try:
        return _slots.get()
    except LookupError:
        _slots.set(Semaphore(POOL_SIZE))
        return _slots.get()


class AdmissionControl:
    """Pure ASGI middleware: the slot is held until the app has finished, cleanup (session close) included."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        async with _semaphore():
            await self.app(scope, receive, send)
