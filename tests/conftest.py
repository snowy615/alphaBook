"""Shared fixtures for OrderBook tests."""

import pytest
from decimal import Decimal
from app.order_book import Order, OrderBook


@pytest.fixture
def book() -> OrderBook:
    """Return a fresh, empty OrderBook."""
    return OrderBook()


def make_order(
    *,
    order_id: str = "o1",
    user_id: str = "user_A",
    side: str = "BUY",
    price: str = "100.00",
    qty: str = "10",
    ts: int | None = None,
) -> Order:
    """Helper to build an Order with sensible defaults.

    All numeric values are accepted as strings and converted to Decimal
    to match production usage.
    """
    kw = dict(
        id=order_id,
        user_id=user_id,
        side=side,
        price=Decimal(price),
        qty=Decimal(qty),
    )
    if ts is not None:
        kw["ts"] = ts
    return Order(**kw)


def make_buy(**kw) -> Order:
    """Shortcut for ``make_order(side="BUY", ...)``."""
    kw.setdefault("side", "BUY")
    return make_order(**kw)


def make_sell(**kw) -> Order:
    """Shortcut for ``make_order(side="SELL", ...)``."""
    kw.setdefault("side", "SELL")
    return make_order(**kw)


@pytest.fixture(autouse=True)
def _applications_open_and_no_dns(monkeypatch):
    """The real closing dates are fixed calendar dates (now past), so every
    test runs as though applications were still open unless it sets its own
    dates. And no DNS from the tests: a typed Oxford address counts as
    deliverable. TestClosingDates and TestMailDomainCheck override these."""
    import datetime as dt
    from app import applications as ap
    far = dt.datetime(2099, 1, 1, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(ap, "NEW_APPLICATIONS_CLOSE", far)
    monkeypatch.setattr(ap, "STARTED_APPLICATIONS_CLOSE", far)

    async def takes_mail(domain):
        return True
    monkeypatch.setattr(ap, "_domain_takes_mail", takes_mail)


@pytest.fixture(autouse=True)
def _fresh_collection_cache():
    """The review page caches users and sign-ups for a minute; each test
    starts with none, so one test's data never shows up in another."""
    from app import applications as ap
    ap._collection_cache.clear()
    yield
    ap._collection_cache.clear()


@pytest.fixture(autouse=True)
def _fresh_live_games():
    """Live game tables are kept in memory (app/live.py). Each test starts
    with none, and writes go straight to the (fake) database instead of the
    background, since each test request runs in its own event loop."""
    from app import live
    live.WRITE_BEHIND = False
    for store in live.STORES:
        store.clear()
    # Short in-memory caches (app/me.py, app/applications.py, app/scores.py)
    # mustn't carry from one test's database to the next.
    from app import applications, me, scores
    applications._fast_track_seen = None
    me._trades_cache.clear()
    scores._last_ledger_version, scores._last_full_sync, scores._last_market_sync = -1, 0.0, 0.0
    scores._synced_market.clear()
    from app import auth, ledger, main as app_main
    ledger.reset()
    auth.forget_users()
    app_main.clear_short_caches()
    yield
    for store in live.STORES:
        store.clear()
    live.WRITE_BEHIND = True
