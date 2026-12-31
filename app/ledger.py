"""
Everyone's trading positions and P&L, kept in memory.
=====================================================

The leaderboard, the scorecard and the admin dashboard all need every
user's P&L. That used to mean reading and decoding the whole ``trades``
collection each time: thousands of documents, seconds of CPU on the one
process that also serves every live game, so everybody's table froze while
one person looked at the leaderboard.

Here the trades are read once, in the background and in small steps, and
after that each new trade is applied as it is saved (``record``). Reading
the figures is then a walk over a dict: no database, no waiting.

One process serves the site (Cloud Run max-instances 1) and it is the only
writer of trades, so memory stays in step with Firestore. Anything that
deletes trades calls ``reset`` and the ledger is read again.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from decimal import Decimal
from typing import Callable, Dict, List, Optional, Tuple

from app import db as db_module

log = logging.getLogger("uvicorn.error")

_positions: Dict[str, Dict[str, dict]] = {}     # user -> symbol -> {qty, total_cost, realized_pnl}
_counts: Dict[str, int] = {}
_loaded = False
_loading: Optional[asyncio.Task] = None
_pending: List[tuple] = []        # trades saved while the first read was still running
_version = 0                      # goes up whenever the figures change
_FIELDS = ["symbol", "buyer_id", "seller_id", "price", "qty", "created_at"]
_EPOCH = dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def version() -> int:
    return _version


def loaded() -> bool:
    return _loaded


def reset() -> None:
    """Forget everything: the next reader loads the trades again. Called
    when trades are deleted (a user, a game, or all of them)."""
    global _loaded, _loading, _version
    if _loading is not None and not _loading.done():
        _loading.cancel()
    _positions.clear()
    _counts.clear()
    _pending.clear()
    _loaded, _loading = False, None
    _version += 1


def _pos(uid: str, sym: str) -> dict:
    return _positions.setdefault(uid, {}).setdefault(sym, {
        "qty": Decimal("0"), "total_cost": Decimal("0"), "realized_pnl": Decimal("0")})


def _pnl_apply_buy(pos: dict, price: Decimal, qty: Decimal) -> None:
    """Apply a buy fill to a {qty, total_cost, realized_pnl} position dict."""
    if pos["qty"] >= 0:
        # Opening/adding to long
        pos["total_cost"] += price * qty
        pos["qty"] += qty
    else:
        # Covering short
        close_qty = min(qty, abs(pos["qty"]))
        avg_short = abs(pos["total_cost"] / pos["qty"])
        pos["realized_pnl"] += (avg_short - price) * close_qty

        pos["qty"] += qty
        remaining = qty - close_qty

        if pos["qty"] > 0:
            pos["total_cost"] = price * remaining
        elif pos["qty"] == 0:
            pos["total_cost"] = Decimal("0")
        else:
            # Partial cover: remove the covered portion from cost basis
            pos["total_cost"] -= avg_short * close_qty


def _pnl_apply_sell(pos: dict, price: Decimal, qty: Decimal) -> None:
    """Apply a sell fill to a {qty, total_cost, realized_pnl} position dict."""
    if pos["qty"] <= 0:
        # Opening/adding to short
        pos["total_cost"] += price * qty
        pos["qty"] -= qty
    else:
        # Closing long
        close_qty = min(qty, pos["qty"])
        avg_long = pos["total_cost"] / pos["qty"]
        pos["realized_pnl"] += (price - avg_long) * close_qty

        pos["qty"] -= qty
        remaining = qty - close_qty

        if pos["qty"] < 0:
            pos["total_cost"] = price * remaining
        elif pos["qty"] == 0:
            pos["total_cost"] = Decimal("0")
        else:
            # Partial close: remove the sold portion from cost basis
            pos["total_cost"] -= avg_long * close_qty


def _apply(symbol: str, buyer_id: str, seller_id: str, price, qty) -> None:
    price, qty = Decimal(str(price)), Decimal(str(qty))
    _pnl_apply_buy(_pos(buyer_id, symbol), price, qty)
    _pnl_apply_sell(_pos(seller_id, symbol), price, qty)
    _counts[buyer_id] = _counts.get(buyer_id, 0) + 1
    _counts[seller_id] = _counts.get(seller_id, 0) + 1


def record(trade_id: str, symbol: str, buyer_id: str, seller_id: str, price, qty) -> None:
    """A trade was just saved: add it. While the first read is still running
    it's queued (the read may or may not have seen it) and added after."""
    global _version
    if not _loaded:
        if _loading is not None:
            _pending.append((trade_id, symbol, buyer_id, seller_id, price, qty))
        return
    _apply(symbol, str(buyer_id), str(seller_id), price, qty)
    _version += 1


def _when(value) -> dt.datetime:
    if not isinstance(value, dt.datetime):
        return _EPOCH
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


async def _load() -> None:
    global _loaded, _version
    query = db_module.db.collection("trades")
    try:
        query = query.select(_FIELDS)           # only what the sums need
    except AttributeError:
        pass
    rows: List[tuple] = []
    seen = set()

    def take(doc) -> None:
        d = doc.to_dict() or {}
        if d.get("symbol") and d.get("buyer_id") and d.get("seller_id"):
            rows.append((_when(d.get("created_at")), d["symbol"], str(d["buyer_id"]), str(d["seller_id"]),
                         d.get("price") or "0", d.get("qty") or "0"))
        seen.add(doc.id)

    if hasattr(query, "stream"):
        n = 0
        async for doc in query.stream():
            take(doc)
            n += 1
            if n % 100 == 0:
                await asyncio.sleep(0)          # let live games answer in between
    else:
        for doc in await query.get():
            take(doc)

    # Cost-basis accounting depends on order: oldest first.
    rows.sort(key=lambda r: r[0])
    _positions.clear()
    _counts.clear()
    for i, (_, symbol, buyer, seller, price, qty) in enumerate(rows):
        _apply(symbol, buyer, seller, price, qty)
        if i % 500 == 499:
            await asyncio.sleep(0)
    for trade_id, symbol, buyer, seller, price, qty in _pending:
        if trade_id not in seen:
            _apply(symbol, str(buyer), str(seller), price, qty)
    _pending.clear()
    _loaded = True
    _version += 1
    log.info("[LEDGER] %d trades loaded for %d traders", len(rows), len(_positions))


def start_loading() -> None:
    """Begin the first read in the background (at startup), if it hasn't."""
    global _loading
    if _loaded or (_loading is not None and not _loading.done()) or db_module.db is None:
        return
    _loading = asyncio.get_running_loop().create_task(_load())


async def ensure_loaded() -> None:
    if _loaded:
        return
    start_loading()
    task = _loading
    if task is not None:
        await asyncio.shield(task)


def trade_counts() -> Dict[str, int]:
    return dict(_counts)


def pnls(price_of: Callable[[str], Optional[float]]) -> Dict[str, float]:
    """Each trader's total P&L: realized, plus open positions marked at
    ``price_of(symbol)`` (nothing is added for a symbol with no price)."""
    out: Dict[str, float] = {}
    marks: Dict[str, Decimal] = {}
    for uid, syms in _positions.items():
        total = Decimal("0")
        for symbol, pos in syms.items():
            qty = pos["qty"]
            if symbol not in marks:
                p = price_of(symbol)
                marks[symbol] = Decimal(str(p)) if p else Decimal("0")
            ref = marks[symbol]
            unrealized = Decimal("0")
            if qty != 0 and ref > 0:
                avg = pos["total_cost"] / abs(qty)
                unrealized = (ref - avg) * qty if qty > 0 else (avg - ref) * abs(qty)
            total += pos["realized_pnl"] + unrealized
        out[uid] = float(total)
    return out


def positions_of(uid: str) -> Dict[str, Tuple[Decimal, Decimal, Decimal]]:
    """One trader's positions: symbol -> (qty, total_cost, realized_pnl)."""
    return {s: (p["qty"], p["total_cost"], p["realized_pnl"]) for s, p in _positions.get(str(uid), {}).items()}
