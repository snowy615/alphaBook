"""Overload protection: shed polls before the server falls over.
==============================================================

The app is one process on one Cloud Run instance (it has to be: the order
book and live games are in memory). If requests arrive faster than it can
answer them they queue, every answer gets slower, browsers wait longer, and
past Cloud Run's per-instance limit everything is refused (HTTP 429), page
loads and moves included. That's how the site went down in November 2026.

The sign of real overload is the event loop falling behind: the one CPU is
busy, so everything waits its turn. (A count of requests in progress is not a
good sign on its own: most of those are just waiting on Firestore, which
costs nothing.) A watcher measures how late a 0.1 s timer fires. When it's
more than ``SHED_LAG`` seconds late, or more than ``SHED_POLLS_AT`` requests
are in progress, this middleware answers *polls* (a page asking "anything
new?") at once with 503 and ``Retry-After``; the page's poll loop
(static/poll.js) backs off and asks again a moment later, so the table just
updates a little late while moves, sign-ins and page loads still go through.
Past ``SHED_ALL_AT`` requests in progress it refuses everything but this
status page, so the process can't be buried.

It also keeps the last minute of response times for ``GET /admin/load``.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Deque, Dict, Tuple

from fastapi import APIRouter, Depends

from app.admin import require_admin
from app.models import User

SHED_LAG = 0.3             # seconds the event loop is behind before polls are turned away
SHED_POLLS_AT = 350        # ... or requests in progress
SHED_ALL_AT = 700          # ... before everything is (Cloud Run is set to allow 800 per instance)
RETRY_AFTER = "2"
WINDOW_SECONDS = 60
LAG_TICK = 0.1

# A poll: a GET the page repeats on a timer. Game tables end in /state.
POLL_SUFFIXES = ("/state",)
POLL_PREFIXES = ("/book/", "/trades", "/news", "/orders", "/positions", "/leaderboard", "/ticker",
                 "/api/market/live")
NEVER_SHED = ("/admin/load", "/static/", "/healthz")


def is_poll(method: str, path: str) -> bool:
    return method == "GET" and (path.endswith(POLL_SUFFIXES) or path.startswith(POLL_PREFIXES))


class _Load:
    def __init__(self):
        self.in_flight = 0
        self.peak = 0
        self.shed: Dict[str, int] = {"polls": 0, "all": 0}
        self.done: Deque[Tuple[float, float, int]] = deque(maxlen=50000)   # (finished at, seconds, status)
        self.lag = 0.0                  # how late the last timer fired, seconds
        self.idle = 0                   # bumped each time the last request in progress finishes
        self.peak_lag = 0.0
        self._watcher = None

    def watch(self) -> None:
        """Start the lag watcher (once, from inside the running loop)."""
        if self._watcher is None or self._watcher.done():
            self._watcher = asyncio.get_running_loop().create_task(self._watch())

    async def _watch(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            t, idle, busy = loop.time(), self.idle, self.in_flight > 0
            await asyncio.sleep(LAG_TICK)
            if not busy or idle != self.idle or self.in_flight == 0:
                # Idle for some of the tick. Cloud Run gives the instance CPU only
                # while a request is in progress, so an idle timer fires seconds
                # late; that isn't load, and a server with nothing to do can't be
                # overloaded.
                self.lag = 0.0
                continue
            late = max(0.0, loop.time() - t - LAG_TICK)
            # Rise at once, fall gently, so one quiet tick doesn't reopen the gate mid-storm.
            self.lag = late if late > self.lag else 0.7 * self.lag + 0.3 * late
            self.peak_lag = max(self.peak_lag, late)

    @property
    def overloaded(self) -> bool:
        return self.lag > SHED_LAG or self.in_flight >= SHED_POLLS_AT

    def summary(self) -> Dict[str, object]:
        now = time.monotonic()
        recent = [(d, s) for t, d, s in self.done if now - t <= WINDOW_SECONDS]
        times = sorted(d for d, _ in recent)

        def pct(q: float) -> float:
            return round(times[min(len(times) - 1, int(q * len(times)))], 3) if times else 0.0
        return {"in_flight": self.in_flight, "peak_in_flight": self.peak,
                "loop_lag_seconds": round(self.lag, 3), "peak_loop_lag_seconds": round(self.peak_lag, 3),
                "requests_last_minute": len(recent), "per_second": round(len(recent) / WINDOW_SECONDS, 1),
                "p50_seconds": pct(0.5), "p95_seconds": pct(0.95), "p99_seconds": pct(0.99),
                "errors_last_minute": sum(1 for _, s in recent if s >= 500),
                "shed": dict(self.shed), "shed_lag": SHED_LAG, "shed_polls_at": SHED_POLLS_AT,
                "shed_all_at": SHED_ALL_AT}


load = _Load()


async def _busy(send, why: str) -> None:
    body = ('{"detail":"The server is busy; trying again in a moment (%s)."}' % why).encode()
    await send({"type": "http.response.start", "status": 503,
                "headers": [(b"content-type", b"application/json"), (b"retry-after", RETRY_AFTER.encode()),
                            (b"cache-control", b"no-store"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


class OverloadMiddleware:
    """Plain ASGI (no per-request overhead beyond a counter)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        load.watch()
        if load.in_flight == 0:
            load.lag = 0.0              # it was idle: any lag on record is the CPU being parked
        path, method = scope.get("path", ""), scope.get("method", "GET")
        if not path.startswith(NEVER_SHED):
            if load.in_flight >= SHED_ALL_AT:
                load.shed["all"] += 1
                return await _busy(send, "full")
            if load.overloaded and is_poll(method, path):
                load.shed["polls"] += 1
                return await _busy(send, "poll")
        status = {"code": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        load.in_flight += 1
        load.peak = max(load.peak, load.in_flight)
        started = time.monotonic()
        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            load.in_flight -= 1
            if load.in_flight == 0:
                load.idle += 1
            now = time.monotonic()
            load.done.append((now, now - started, status["code"]))


router = APIRouter()


@router.get("/admin/load")
async def load_status(admin: User = Depends(require_admin)):
    """How busy the server is right now, and what the live games hold."""
    from app import live
    return {**load.summary(), "live_games": live.stats()}
