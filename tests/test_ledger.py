"""The in-memory trade ledger (app/ledger.py): read once, kept up to date."""
import asyncio
import datetime as dt

import pytest

from app import db as db_module
from app import ledger
from tests.fakefs import FakeFirestore


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def db(monkeypatch):
    db = FakeFirestore()
    t0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
    # amy buys 10 @ 100 from bot, then sells 4 @ 110 to ben
    db.put("trades/t1", {"symbol": "AAPL", "buyer_id": "amy", "seller_id": "bot", "price": "100", "qty": "10",
                         "created_at": t0})
    db.put("trades/t2", {"symbol": "AAPL", "buyer_id": "ben", "seller_id": "amy", "price": "110", "qty": "4",
                         "created_at": t0 + dt.timedelta(minutes=1)})
    monkeypatch.setattr(db_module, "db", db)
    ledger.reset()
    return db


class TestLedger:
    def test_it_reads_the_trades_once_and_marks_open_positions(self, db):
        async def go():
            await ledger.ensure_loaded()
            reads = db.ops["read"]
            await ledger.ensure_loaded()
            await ledger.ensure_loaded()
            return reads, db.ops["read"]
        before, after = run(go())
        assert before == after                                   # no second read of the collection
        pnls = ledger.pnls(lambda s: 120.0)
        assert pnls["amy"] == pytest.approx(4 * 10 + 6 * 20)     # 40 realized, 6 left marked at 120
        assert pnls["ben"] == pytest.approx(4 * 10)
        assert ledger.trade_counts() == {"amy": 2, "bot": 1, "ben": 1}

    def test_a_new_trade_is_added_without_reading_again(self, db):
        async def go():
            await ledger.ensure_loaded()
            reads = db.ops["read"]
            ledger.record("t3", "AAPL", "bot", "amy", "130", "6")    # amy sells the rest
            return reads, db.ops["read"]
        before, after = run(go())
        assert before == after
        assert ledger.pnls(lambda s: 999.0)["amy"] == pytest.approx(4 * 10 + 6 * 30)   # flat: price no longer matters
        assert ledger.trade_counts()["amy"] == 3

    def test_a_trade_saved_while_loading_is_counted_exactly_once(self, db):
        async def go():
            ledger.start_loading()
            ledger.record("t2", "AAPL", "ben", "amy", "110", "4")    # already in the database: not doubled
            ledger.record("t9", "AAPL", "cy", "bot", "100", "1")     # too new for the read: added after it
            await ledger.ensure_loaded()
        run(go())
        assert ledger.trade_counts() == {"amy": 2, "bot": 2, "ben": 1, "cy": 1}

    def test_reset_reads_again(self, db):
        run(ledger.ensure_loaded())
        db.put("trades/t5", {"symbol": "AAPL", "buyer_id": "dee", "seller_id": "bot", "price": "100", "qty": "1",
                             "created_at": dt.datetime(2026, 12, 2, tzinfo=dt.timezone.utc)})
        assert "dee" not in ledger.trade_counts()
        ledger.reset()
        run(ledger.ensure_loaded())
        assert ledger.trade_counts()["dee"] == 1

    def test_all_user_stats_come_from_the_ledger(self, db, monkeypatch):
        from app import admin
        from app import market_data
        monkeypatch.setattr(market_data, "get_ref_price", lambda s: 120.0)
        db.put("custom_games/g1", {"symbol": "GAME1", "expected_value": 50})
        db.put("trades/t6", {"symbol": "GAME1", "buyer_id": "amy", "seller_id": "bot", "price": "40", "qty": "2",
                             "created_at": dt.datetime(2026, 12, 3, tzinfo=dt.timezone.utc)})
        pnls, counts = run(admin.calculate_all_user_stats())
        assert pnls["amy"] == pytest.approx(40 + 120 + 2 * 10)       # the game marks at its expected value
        assert counts["amy"] == 3
