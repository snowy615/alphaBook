"""
Market-maker bot for AlphaBook's market simulation.

Design goals
------------
1. ALWAYS have orders in the book — never wipe the whole ladder at once.
2. GRADUAL updates — at most MAX_UPDATES_PER_TICK level changes per tick so
   the order book evolves smoothly instead of flashing in and out.
3. REALISTIC depth — qty varies per level (more size further out) with small
   random jitter, giving a natural-looking ladder.
4. DELAYED sweeps — a user order is only swept if it has been clearly
   off-market (> SWEEP_THRESHOLD_BPS from mid) for at least SWEEP_DELAY_SEC
   seconds.  Mild mismatches are left alone; only truly ridiculous prices
   disappear.

Architecture
------------
Each symbol gets its own async loop running every TICK_SEC seconds.
The bot tracks exactly which order is sitting at each level (bid_0 … bid_4,
ask_0 … ask_4).  Each tick it:
  a) computes where each level *should* be given the current mid price,
  b) identifies levels that are missing, consumed by a fill, or more than
     LEVEL_TOLERANCE_BPS from their target,
  c) cancels-and-replaces the most-deviated levels, up to MAX_UPDATES_PER_TICK,
  d) checks for user orders that have been off-market long enough to sweep.
"""

import asyncio
import logging
import random
import time
import traceback
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Coroutine, Dict, List, Optional, Tuple

from app import trade_tape
from app.market_data import get_official_price, get_ref_price
from app.order_book import Order as BookOrder
from app.state import books, locks

log = logging.getLogger("uvicorn.error")

# ── Identity ──────────────────────────────────────────────────────────────────
BOT_USER_ID = "__MM_BOT__"

# ── Quoting parameters ────────────────────────────────────────────────────────
# Pacing is deliberately human-like: this bot exists so students always have
# a counterparty, not to look like an HFT. Keep the ladder visually stable.
LEVELS: int             = 5      # price levels per side
HALF_SPREAD_BPS: int    = 8      # innermost level offset from mid (basis points)
LEVEL_STEP_BPS: int     = 5      # gap between consecutive levels (bps)
LEVEL_TOLERANCE_BPS: float = 5.0 # skip update if within this many bps of target
BASE_QTY: int           = 30     # shares at the tightest (innermost) level
QTY_STEP: int           = 8      # extra shares per outer level
QTY_JITTER: int         = 7      # ±random variation on each level

# ── Update pacing ─────────────────────────────────────────────────────────────
TICK_SEC: float             = 3.0   # how often the loop runs per symbol
MAX_UPDATES_PER_TICK: int   = 1     # max price-adjustment moves per tick
MAX_REFILLS_PER_TICK: int   = 4     # missing/consumed levels replaced per tick
BROADCAST_EVERY_N_TICKS: int = 3    # heartbeat broadcast even with no changes (~9s)

# ── Sweep parameters ──────────────────────────────────────────────────────────
SWEEP_THRESHOLD_BPS: int = 55    # bps off-market before a user order is flagged
SWEEP_DELAY_SEC: float   = 5.0   # seconds flagged before actually swept

# ── Simulated flow (bot prints) ───────────────────────────────────────────────
# ~0.15 per 3s tick ≈ one print every ~20s, roughly the cadence of a
# human clicking around the ladder.
PRINT_PROB: float = 0.15         # chance per tick of a liquidity-taking print
PRINT_QTY_MIN: int = 2
PRINT_QTY_MAX: int = 14
PRINT_BIAS_MAX: float = 0.35     # max tilt of buy/sell odds from the fair-value gap

# ── Quote center dynamics ─────────────────────────────────────────────────────
# The bot quotes around its own opinion of the market (the "center"), not
# directly on the API price. Each tick the center is pulled toward the real
# quote a little, so the book converges to reality smoothly instead of
# snapping, and carries its own small random walk so the market has life.
FAIR_PULL: float          = 0.25  # fraction of the fair-value gap closed per tick
MAX_DRIFT_BP_PER_TICK: float = 6  # normal cap on center movement per tick
CATCHUP_DRIFT_BP: float   = 25    # faster cap while the gap is > CATCHUP_GAP_BP
CATCHUP_GAP_BP: float     = 50
CENTER_NOISE_BP: float    = 1.0   # random walk noise per tick
SNAP_GAP_BP: float        = 100   # a real price this far off is jumped to, not crept toward

# ── Never a crossed book ──────────────────────────────────────────────────────
# If the center has moved this far since the ladder was last fully placed,
# the whole ladder is re-placed at once: moving it a level at a time would
# leave stale bids above fresh asks (or the reverse) in the meantime.
REQUOTE_ALL_BP: float     = 12

# ── Startup ───────────────────────────────────────────────────────────────────
STARTUP_DELAY_SEC: float = 10.0  # wait for yfinance prices before quoting


# ── Per-level state ───────────────────────────────────────────────────────────
@dataclass
class _Level:
    order_id: str
    price: Decimal


# ── Module-level state (one entry per symbol) ─────────────────────────────────
_bot_bids: Dict[str, List[Optional[_Level]]] = {}   # symbol → [level0 … level4]
_bot_asks: Dict[str, List[Optional[_Level]]] = {}
_pending_sweeps: Dict[str, Dict[str, float]] = defaultdict(dict)  # {order_id: sweep_at}
_tick_counter: Dict[str, int] = defaultdict(int)
_last_tick: Dict[str, float] = defaultdict(float)
_quote_center: Dict[str, float] = {}   # the bot's own market, per symbol
_ladder_center: Dict[str, float] = {}  # center the whole ladder was last placed around

_broadcast_fn: Optional[Callable] = None
_fill_handler: Optional[Callable[..., Coroutine]] = None

_started = False


# ── Helpers ───────────────────────────────────────────────────────────────────

def _round_px(raw: float, ref: float) -> Decimal:
    """Round to 2 decimal places for stocks; more for very cheap instruments."""
    decimals = 2 if ref >= 1.0 else 6
    return Decimal(str(round(raw, decimals)))


def _target_prices(mid: float) -> Tuple[List[Decimal], List[Decimal]]:
    """Return (bid_targets, ask_targets) for all LEVELS."""
    bids, asks = [], []
    for i in range(LEVELS):
        bps = HALF_SPREAD_BPS + i * LEVEL_STEP_BPS
        bids.append(_round_px(mid * (1.0 - bps / 10_000.0), mid))
        asks.append(_round_px(mid * (1.0 + bps / 10_000.0), mid))
    return bids, asks


def _make_qty(level_index: int) -> Decimal:
    """Varied qty — more size at outer levels with random jitter."""
    base = BASE_QTY + level_index * QTY_STEP
    jitter = random.randint(-QTY_JITTER, QTY_JITTER)
    return Decimal(str(max(10, base + jitter)))


def _tick(ref: float) -> Decimal:
    return Decimal("0.01") if ref >= 1.0 else Decimal("0.000001")


def _best_other(book, side: str) -> Optional[Decimal]:
    """Best resting price on ``side`` ("BUY" = bids, "SELL" = asks) among
    everyone's orders but the bot's."""
    levels = book.bids if side == "BUY" else book.asks
    prices = [px for px, dq in levels.items() if any(o.user_id != BOT_USER_ID for o in dq)]
    if not prices:
        return None
    return max(prices) if side == "BUY" else min(prices)


def _non_crossing(book, side: str, price: Decimal, ref: float) -> Decimal:
    """The bot's price, moved back if it would cross someone's resting order.
    The bot puts orders straight into the book without matching, so a bid
    at or above a resting ask would leave the book crossed."""
    if side == "BUY":
        other = _best_other(book, "SELL")
        if other is not None and price >= other:
            return other - _tick(ref)
    else:
        other = _best_other(book, "BUY")
        if other is not None and price <= other:
            return other + _tick(ref)
    return price


def _uncross(book) -> int:
    """Last line of defence: while the best bid is at or above the best ask,
    pull the bot's order at whichever top is the bot's. Returns how many
    orders were pulled."""
    pulled = 0
    for _ in range(4 * LEVELS):
        bb, ba = book._best_bid(), book._best_ask()
        if bb is None or ba is None or bb < ba:
            break
        bot = next((o for o in book.asks[ba] if o.user_id == BOT_USER_ID), None) \
            or next((o for o in book.bids[bb] if o.user_id == BOT_USER_ID), None)
        if bot is None:
            break   # two people's orders crossing can't come from matching; leave it
        book.cancel(bot.id, BOT_USER_ID)
        pulled += 1
    return pulled


def _place_bot_order(book, side: str, price: Decimal, level_index: int) -> _Level:
    """Insert one bot resting order directly into the book."""
    oid = str(uuid.uuid4())
    qty = _make_qty(level_index)
    order = BookOrder(
        id=oid, user_id=BOT_USER_ID, side=side,
        price=price, qty=qty, orig_qty=qty,
    )
    if side == "BUY":
        book.bids.setdefault(price, deque()).append(order)
    else:
        book.asks.setdefault(price, deque()).append(order)
    return _Level(order_id=oid, price=price)


def _update_quotes(symbol: str, book, mid: float) -> int:
    """
    Incrementally update at most MAX_UPDATES_PER_TICK bot levels.

    Priority order:
      1. Levels with no order at all (missing)
      2. Levels whose order was consumed by a fill (no longer in book)
      3. Levels furthest from their target price (most deviated first)

    Returns the number of levels actually updated.
    """
    bids_state = _bot_bids.setdefault(symbol, [None] * LEVELS)
    asks_state = _bot_asks.setdefault(symbol, [None] * LEVELS)

    bid_targets, ask_targets = _target_prices(mid)

    # A real move: re-place the whole ladder in one go.
    last = _ladder_center.get(symbol)
    if last is None or abs(mid - last) / last * 10_000 > REQUOTE_ALL_BP:
        for state_list in (bids_state, asks_state):
            for i, lvl in enumerate(state_list):
                if lvl is not None:
                    book.cancel(lvl.order_id, BOT_USER_ID)
                state_list[i] = None
        for i in range(LEVELS):
            bids_state[i] = _place_bot_order(book, "BUY", _non_crossing(book, "BUY", bid_targets[i], mid), i)
            asks_state[i] = _place_bot_order(book, "SELL", _non_crossing(book, "SELL", ask_targets[i], mid), i)
        _ladder_center[symbol] = mid
        return 2 * LEVELS

    # Build candidate list: (priority_score, side, level_index, target_price)
    # Higher score → higher update priority
    candidates: List[Tuple[float, str, int, Decimal]] = []

    for i, target in enumerate(bid_targets):
        lvl = bids_state[i]
        if lvl is None:
            candidates.append((1e9, "BUY", i, target))           # missing
        elif not book.has_active_order(lvl.order_id):
            candidates.append((1e9 - 1, "BUY", i, target))       # consumed
        elif lvl.price >= ask_targets[0]:
            candidates.append((1e9 - 1, "BUY", i, target))       # on the wrong side of the market
        else:
            dev = abs(float(lvl.price) - float(target)) / float(target) * 10_000
            if dev > LEVEL_TOLERANCE_BPS:
                candidates.append((dev, "BUY", i, target))

    for i, target in enumerate(ask_targets):
        lvl = asks_state[i]
        if lvl is None:
            candidates.append((1e9, "SELL", i, target))
        elif not book.has_active_order(lvl.order_id):
            candidates.append((1e9 - 1, "SELL", i, target))
        elif lvl.price <= bid_targets[0]:
            candidates.append((1e9 - 1, "SELL", i, target))
        else:
            dev = abs(float(lvl.price) - float(target)) / float(target) * 10_000
            if dev > LEVEL_TOLERANCE_BPS:
                candidates.append((dev, "SELL", i, target))

    # Most urgent first
    candidates.sort(key=lambda x: x[0], reverse=True)

    # Missing/consumed levels refill quickly (an empty ladder looks broken);
    # price adjustments are throttled hard so the book stays visually calm.
    updates = 0
    refills = 0
    adjustments = 0
    for score, side, i, target_px in candidates:
        is_refill = score >= 1e9 - 1
        if is_refill:
            if refills >= MAX_REFILLS_PER_TICK:
                continue
        else:
            if adjustments >= MAX_UPDATES_PER_TICK:
                continue

        state_list = bids_state if side == "BUY" else asks_state

        # Cancel old order if still resting (may already be consumed)
        existing = state_list[i]
        if existing is not None:
            book.cancel(existing.order_id, BOT_USER_ID)
        state_list[i] = None

        # Place fresh order, never across someone's resting order
        state_list[i] = _place_bot_order(book, side, _non_crossing(book, side, target_px, mid), i)
        updates += 1
        if is_refill:
            refills += 1
        else:
            adjustments += 1

    return updates


def _check_pending_sweeps(symbol: str, book, mid: float) -> List[dict]:
    """
    Two-phase sweep:
      Phase 1 — flag user orders that are > SWEEP_THRESHOLD_BPS off-market.
      Phase 2 — execute the sweep on any that have been flagged ≥ SWEEP_DELAY_SEC.

    Also cleans up flags for orders that came back in-range or were cancelled
    by the user themselves.
    """
    now = time.time()
    threshold = SWEEP_THRESHOLD_BPS / 10_000.0
    pending = _pending_sweeps[symbol]
    fills: List[dict] = []

    # ── Clean up stale flags (user cancelled, or order got filled elsewhere) ──
    for oid in list(pending.keys()):
        if not book.has_active_order(oid):
            del pending[oid]

    # ── Scan bids: flag/sweep user bids above mid + threshold ─────────────────
    upper_limit = mid * (1.0 + threshold)
    for px in list(book.bids.keys()):
        dq = book.bids.get(px)
        if dq is None:
            continue
        if float(px) > upper_limit:
            # Flag non-bot orders in this price bucket
            for order in list(dq):
                if order.user_id == BOT_USER_ID:
                    continue
                oid = order.id
                if oid not in pending:
                    pending[oid] = now + SWEEP_DELAY_SEC   # start the clock
                elif now >= pending[oid]:
                    # Sweep time — bot sells to this buyer
                    fill_qty = order.qty
                    fills.append({
                        "price": px, "qty": fill_qty,
                        "buyer_id": order.user_id,
                        "seller_id": BOT_USER_ID,
                        "maker_order_id": oid,
                        "maker_orig_qty": order.orig_qty,
                        "maker_remaining": Decimal("0"),
                    })
                    dq.remove(order)
                    if not dq:
                        del book.bids[px]
                    pending.pop(oid, None)
        else:
            # Back in range — remove flags for any orders here
            for order in dq:
                pending.pop(order.id, None)

    # ── Scan asks: flag/sweep user asks below mid - threshold ─────────────────
    lower_limit = mid * (1.0 - threshold)
    for px in list(book.asks.keys()):
        dq = book.asks.get(px)
        if dq is None:
            continue
        if float(px) < lower_limit:
            for order in list(dq):
                if order.user_id == BOT_USER_ID:
                    continue
                oid = order.id
                if oid not in pending:
                    pending[oid] = now + SWEEP_DELAY_SEC
                elif now >= pending[oid]:
                    fill_qty = order.qty
                    fills.append({
                        "price": px, "qty": fill_qty,
                        "buyer_id": BOT_USER_ID,
                        "seller_id": order.user_id,
                        "maker_order_id": oid,
                        "maker_orig_qty": order.orig_qty,
                        "maker_remaining": Decimal("0"),
                    })
                    dq.remove(order)
                    if not dq:
                        del book.asks[px]
                    pending.pop(oid, None)
        else:
            for order in dq:
                pending.pop(order.id, None)

    return fills


# ── Quote center ──────────────────────────────────────────────────────────────

def _fair_value(symbol: str) -> Optional[float]:
    """The engine's live reference price: the real quote plus its bounded
    walk (market_data keeps it within a band of the real price), so the book
    keeps moving between quotes and while the US market is closed. The bare
    real quote only if there's no reference price yet."""
    return get_ref_price(symbol) or get_official_price(symbol)


def _update_center(symbol: str) -> Optional[float]:
    """
    Advance the bot's quoting center one tick: capped pull toward the real
    quote plus a small random walk. Returns the new center (or None if no
    price information exists yet).
    """
    fair = _fair_value(symbol)
    center = _quote_center.get(symbol)

    if center is None or center <= 0:
        if fair is None or fair <= 0:
            return None
        _quote_center[symbol] = float(fair)
        return _quote_center[symbol]

    step = 0.0
    if fair is not None and fair > 0 and abs(fair - center) / center * 10_000 > SNAP_GAP_BP:
        # A real price far from where the bot has been quoting (a restart
        # that started from a stale seed, a gap in quotes): go straight there.
        _quote_center[symbol] = float(fair)
        return _quote_center[symbol]
    if fair is not None and fair > 0:
        gap_bp = abs(fair - center) / center * 10_000
        cap_bp = CATCHUP_DRIFT_BP if gap_bp > CATCHUP_GAP_BP else MAX_DRIFT_BP_PER_TICK
        cap = center * cap_bp / 10_000
        step = max(-cap, min(cap, FAIR_PULL * (fair - center)))

    noise = center * (CENTER_NOISE_BP / 10_000) * (random.random() - 0.5) * 2.0
    center = max(1e-6, center + step + noise)
    _quote_center[symbol] = center
    return center


def _print_side(symbol: str) -> str:
    """
    Choose the aggressor side for a print, tilted by the fair-value gap:
    when the book trades below the real quote the bot buys more often
    (and vice versa), so its flow pushes the market toward reality.
    """
    p_buy = 0.5
    fair = get_official_price(symbol)
    center = _quote_center.get(symbol)
    if fair and center and center > 0:
        gap_bp = (fair - center) / center * 10_000
        p_buy += max(-PRINT_BIAS_MAX, min(PRINT_BIAS_MAX, gap_bp / 40.0))
    return "BUY" if random.random() < p_buy else "SELL"


# ── Simulated liquidity-taking prints ─────────────────────────────────────────

def _maybe_bot_print(symbol: str, book) -> Optional[dict]:
    """
    With probability PRINT_PROB, the bot takes liquidity at the touch:
    it fills the head order of the best price level (price-time priority),
    exactly like an incoming marketable order would.

    Returns None if no print happened, otherwise a dict:
      - the head order was a bot quote  → {"kind": "bot", price, qty, side}
      - the head order was a user order → {"kind": "user_fill", fill: {...}}
        (a real execution the caller must persist via the fill handler)
    """
    if random.random() > PRINT_PROB:
        return None

    side = _print_side(symbol)                     # taker side, fair-value tilted
    levels = book.asks if side == "BUY" else book.bids
    if not levels:
        return None

    best_px = min(levels) if side == "BUY" else max(levels)
    dq = levels.get(best_px)
    if not dq:
        return None
    head = dq[0]

    qty = Decimal(str(random.randint(PRINT_QTY_MIN, PRINT_QTY_MAX)))
    fill = min(qty, head.qty)
    if fill <= 0:
        return None

    head.qty -= fill
    if head.qty <= 0:
        dq.popleft()
        if not dq:
            del levels[best_px]

    if head.user_id == BOT_USER_ID:
        return {"kind": "bot", "price": best_px, "qty": fill, "side": side}

    # The bot traded against a real resting user order
    if side == "BUY":
        buyer_id, seller_id = BOT_USER_ID, head.user_id
    else:
        buyer_id, seller_id = head.user_id, BOT_USER_ID
    return {"kind": "user_fill", "fill": {
        "price": best_px, "qty": fill,
        "buyer_id": buyer_id, "seller_id": seller_id,
        "maker_order_id": head.id,
        "maker_orig_qty": head.orig_qty,
        "maker_remaining": head.qty,
        "taker_side": side,
    }}


# ── Per-symbol tick ───────────────────────────────────────────────────────────

async def _tick_symbol(symbol: str) -> None:
    """One full market-maker tick: requote, sweep, maybe print, broadcast."""
    _last_tick[symbol] = time.time()
    try:
        mid = _update_center(symbol)
        if mid is None or mid <= 0:
            return

        book  = books[symbol]
        lock  = locks[symbol]

        async with lock:
            n_updates    = _update_quotes(symbol, book, mid)
            n_updates   += _uncross(book)
            sweep_fills  = _check_pending_sweeps(symbol, book, mid)
            print_event  = _maybe_bot_print(symbol, book)
            tick_n       = _tick_counter[symbol]
            _tick_counter[symbol] = (tick_n + 1) % BROADCAST_EVERY_N_TICKS
            need_broadcast = (n_updates > 0 or bool(sweep_fills)
                              or print_event is not None or tick_n == 0)
            snap = book.snapshot(depth=10) if need_broadcast else None

        user_fills = list(sweep_fills)
        if print_event is not None:
            if print_event["kind"] == "bot":
                trade_tape.record(
                    symbol,
                    price=print_event["price"], qty=print_event["qty"],
                    buyer_name="Market Bot", seller_name="Market Bot",
                    taker_side=print_event["side"], kind="bot",
                )
            else:
                user_fills.append(print_event["fill"])

        if user_fills and _fill_handler is not None:
            asyncio.create_task(_fill_handler(symbol, user_fills))

        if snap is not None and _broadcast_fn is not None:
            await _broadcast_fn(symbol, {
                "type": "snapshot",
                "symbol": symbol,
                "book": snap,
                "ref_price": mid,
            })

    except Exception:
        log.error("[MM] %s error:\n%s", symbol, traceback.format_exc())


async def request_tick(symbol: str) -> None:
    """
    Opportunistic tick, called from request handlers (e.g. /book polling).

    Cloud Run throttles CPU between requests, which stalls the background
    loops in production; ticking from the polling requests themselves keeps
    the bot quoting and printing whenever someone is watching the book.
    """
    sym = symbol.upper()
    if sym not in _bot_bids:
        return
    if time.time() - _last_tick[sym] < TICK_SEC:
        return
    await _tick_symbol(sym)


async def _run_mm_for_symbol(symbol: str) -> None:
    # Stagger startup: give the quote bootstrap time to fetch real prices
    await asyncio.sleep(STARTUP_DELAY_SEC + random.uniform(0, 3))
    log.info("[MM] %s: market-maker loop started", symbol)

    while True:
        if time.time() - _last_tick[symbol] >= TICK_SEC:
            await _tick_symbol(symbol)
        await asyncio.sleep(TICK_SEC)


# ── Public entry point ────────────────────────────────────────────────────────

async def start_market_maker(
    symbols: List[str],
    broadcast_fn: Callable,
    fill_handler: Callable[..., Coroutine],
) -> None:
    """
    Launch a market-making loop for every non-custom-game symbol.

    Args:
        symbols:        full list of active game symbols
        broadcast_fn:   async (symbol, payload) → broadcasts WS updates
        fill_handler:   async (symbol, fills)   → records bot fills in DB
    """
    global _started, _broadcast_fn, _fill_handler
    if _started:
        return
    _started = True
    _broadcast_fn = broadcast_fn
    _fill_handler = fill_handler

    market_syms = [s.upper() for s in symbols if not s.upper().startswith("GAME")]
    log.info("[MM] Launching market maker for %s", market_syms)

    for sym in market_syms:
        _bot_bids[sym] = [None] * LEVELS
        _bot_asks[sym] = [None] * LEVELS
        asyncio.create_task(_run_mm_for_symbol(sym))
        await asyncio.sleep(0.4)   # stagger symbol starts
