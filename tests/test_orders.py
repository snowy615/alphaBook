"""Placing and cancelling orders on the main market (app/main.py)."""
import asyncio

import pytest
from fastapi import HTTPException

from app import db as db_module
from app import ledger
from app import main as app_main
from app.models import User
from app.schemas import OrderIn
from app.state import books
from tests.fakefs import FakeFirestore

SYM = "ZZORD"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db(monkeypatch):
    db = FakeFirestore()
    db.put("custom_games/m1", {"symbol": SYM, "name": "Test", "is_active": True, "is_visible": True,
                               "is_paused": False})
    monkeypatch.setattr(db_module, "db", db)
    books.pop(SYM, None)
    app_main.forget_market()
    app_main._order_limiter = app_main.RateLimiter(rate=1000.0, burst=1000.0)

    async def name(uid):
        return uid
    monkeypatch.setattr(app_main, "_resolve_username", name)
    yield db
    books.pop(SYM, None)


def order(side, price, qty="5"):
    return OrderIn(symbol=SYM, side=side, price=str(price), qty=str(qty))


AMY, BEN = User(id="amy", username="amy"), User(id="ben", username="ben")


class TestOrders:
    def test_a_resting_order_is_saved_in_one_write(self, db):
        async def go():
            await app_main.submit_order(order("BUY", 99), AMY)
            return dict(db.ops)
        ops = run(go())
        assert ops["write"] == 1                                      # one round trip, not three
        saved = list(db.peek_all("orders").values())
        assert len(saved) == 1 and saved[0]["status"] == "OPEN" and saved[0]["filled_qty"] == "0"

    def test_a_match_saves_the_trade_and_both_orders_together(self, db):
        async def go():
            await ledger.ensure_loaded()
            await app_main.submit_order(order("BUY", 100), AMY)
            before = db.ops["write"]
            await app_main.submit_order(order("SELL", 100), BEN)
            return db.ops["write"] - before
        assert run(go()) == 1
        statuses = sorted(o["status"] for o in db.peek_all("orders").values())
        assert statuses == ["FILLED", "FILLED"]
        trades = list(db.peek_all("trades").values())
        assert len(trades) == 1 and (trades[0]["buyer_id"], trades[0]["seller_id"]) == ("amy", "ben")
        assert ledger.trade_counts() == {"amy": 1, "ben": 1}          # the totals follow without a re-read

    def test_many_orders_at_once_all_land_and_agree_with_the_book(self, db):
        async def go():
            await asyncio.gather(*[app_main.submit_order(order("BUY", 100, 1), AMY) for _ in range(10)],
                                 *[app_main.submit_order(order("SELL", 100, 1), BEN) for _ in range(10)])
        run(go())
        orders = list(db.peek_all("orders").values())
        assert len(orders) == 20 and all(o["status"] == "FILLED" for o in orders)
        assert len(db.peek_all("trades")) == 10
        assert not books[SYM].bids and not books[SYM].asks

    def test_cancel_takes_it_out_of_the_book_and_marks_it(self, db):
        async def go():
            ack = await app_main.submit_order(order("BUY", 99), AMY)
            with pytest.raises(HTTPException):                         # not somebody else's order
                await app_main.cancel_order(ack.order_id, BEN)
            return await app_main.cancel_order(ack.order_id, AMY), ack.order_id
        out, oid = run(go())
        assert out["status"] == "CANCELED" and db.peek(f"orders/{oid}")["status"] == "CANCELED"
        assert not books[SYM].bids

    def test_a_paused_market_refuses_orders_as_soon_as_an_admin_pauses_it(self, db):
        async def go():
            await app_main.submit_order(order("BUY", 99), AMY)        # market settings now remembered
            db.put("custom_games/m1", {"symbol": SYM, "name": "Test", "is_active": True, "is_visible": True,
                                       "is_paused": True})
            app_main.clear_short_caches()                              # what every admin write does
            with pytest.raises(HTTPException) as exc:
                await app_main.submit_order(order("BUY", 99), AMY)
            return exc.value.status_code
        assert run(go()) == 403

    def test_an_order_that_cannot_be_saved_does_not_stay_in_the_book(self, db, monkeypatch):
        class Boom:
            def set(self, *a, **k):
                pass

            async def commit(self):
                raise RuntimeError("database down")
        monkeypatch.setattr(db, "batch", lambda: Boom())

        async def go():
            with pytest.raises(HTTPException) as exc:
                await app_main.submit_order(order("BUY", 99), AMY)
            return exc.value.status_code
        assert run(go()) == 503
        assert not books[SYM].bids
