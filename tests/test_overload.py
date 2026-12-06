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
