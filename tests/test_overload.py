"""app/overload.py: an overloaded server turns polls away, not moves."""

import asyncio

import pytest

from app import overload


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def _call(method: str, path: str):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}

    asyncio.run(overload.OverloadMiddleware(_ok_app)({"type": "http", "method": method, "path": path}, receive, send))
    start = sent[0]
    return start["status"], dict(start.get("headers", []))


@pytest.fixture(autouse=True)
def fresh_load(monkeypatch):
    monkeypatch.setattr(overload, "load", overload._Load())
    monkeypatch.setattr(overload._Load, "watch", lambda self: None)     # no background task in tests


def test_what_counts_as_a_poll():
    assert overload.is_poll("GET", "/lone-bid/game/abc/state")
    assert overload.is_poll("GET", "/book/AAPL")
    assert not overload.is_poll("POST", "/lone-bid/game/abc/state")
    assert not overload.is_poll("GET", "/lone-bid/game/abc")


def test_a_calm_server_answers_everything():
    assert _call("GET", "/toxic-flow/game/g/state")[0] == 200
    assert overload.load.summary()["requests_last_minute"] == 1


def test_a_lagging_loop_turns_polls_away_but_not_moves():
    overload.load.in_flight = 5                       # busy, and falling behind
    overload.load.lag = overload.SHED_LAG + 0.1
    status, headers = _call("GET", "/toxic-flow/game/g/state")
    assert status == 503 and headers[b"retry-after"] == b"2"
    assert _call("POST", "/toxic-flow/game/g/play")[0] == 200          # moves still go through
    assert _call("GET", "/toxic-flow/game/g")[0] == 200                # and page loads
    assert overload.load.shed["polls"] == 1


def test_too_many_in_progress_turns_polls_away():
    overload.load.in_flight = overload.SHED_POLLS_AT
    assert _call("GET", "/headline/game/g/state")[0] == 503


def test_a_buried_server_refuses_everything_but_its_status_page():
    overload.load.in_flight = overload.SHED_ALL_AT
    assert _call("POST", "/toxic-flow/game/g/play")[0] == 503
    assert _call("GET", "/admin/load")[0] == 200


def test_lag_left_over_from_an_idle_spell_is_ignored():
    # Cloud Run parks the CPU between requests, so the lag timer fires late
    # while nothing is happening. The next poll mustn't be turned away for it.
    overload.load.lag = 5.0
    assert overload.load.in_flight == 0
    assert _call("GET", "/book/AAPL")[0] == 200


def test_the_watcher_measures_lag_only_while_busy():
    import time
    load = overload._Load()

    async def go():
        task = asyncio.get_running_loop().create_task(load._watch())
        await asyncio.sleep(0.05)
        time.sleep(0.5)                               # parked while idle
        await asyncio.sleep(0.15)
        idle_lag = load.lag
        load.in_flight = 1
        await asyncio.sleep(0.15)
        time.sleep(0.5)                               # stuck while serving
        await asyncio.sleep(0.01)
        busy_lag = load.lag
        task.cancel()
        return idle_lag, busy_lag
    idle_lag, busy_lag = asyncio.run(go())
    assert idle_lag == 0.0 and busy_lag > overload.SHED_LAG
