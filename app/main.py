from contextlib import asynccontextmanager
from pathlib import Path
import asyncio, uuid, json, time, logging
from collections import defaultdict
from decimal import Decimal
from typing import Dict, Optional, Set, List
import datetime as dt

log = logging.getLogger("uvicorn.error")

# Load env vars explicitly
from dotenv import load_dotenv
load_dotenv()

from pydantic import BaseModel


from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Depends, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

from app.order_book import Order as BookOrder
from app.schemas import OrderIn, Ack, PriceOut
from app.market_data import start_ref_engine, get_ref_price, set_hint_mid
from app.db import init_firestore
from app import db as db_module
from google.cloud import firestore as firestore_module
from google.cloud.firestore import FieldFilter
from app.auth import router as auth_router, current_bot_user, current_user
from app.models import User, Order as DBOrder, Trade as DBTrade # explicit import
from app.me import router as me_router
from app import me as me_module
from app import ledger
from app.state import books, locks
from app import admin
from app import trade_tape
from app import market_maker
from app.market_data import request_refresh as market_data_refresh
from app.market_maker import start_market_maker, BOT_USER_ID as MM_BOT_USER_ID


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Startup and shutdown lifecycle for the FastAPI application."""
    import traceback

    log.info("=" * 60)
    log.info("🚀 AlphaBook Starting Up...")
    log.info("=" * 60)

    # Initialize database
    try:
        log.info("🔄 Initializing Firestore...")
        init_firestore()
        log.info("✅ Firestore initialized")
    except Exception as e:
        log.error("❌ FATAL: Database initialization error: %s", e)
        traceback.print_exc()
        raise

    # The Quant Outreach event is tied to the application form, so it has to
    # exist; created once, then left for an admin to edit. Never fatal.
    try:
        from app import outreach
        await outreach.ensure_event()
    except Exception as e:
        log.warning("Could not ensure the Quant Outreach event: %s", e)

    # Create admin user if doesn't exist
    try:
        log.info("🔄 Setting up admin user...")
        users_ref = db_module.db.collection("users")

        # Only ever the fixed admin account's own document: never "whoever is
        # called admin", or anyone who took that username would be made admin.
        admin_uid = "admin_user_id"
        admin_doc = await users_ref.document(admin_uid).get()
        if not admin_doc.exists:
            admin_user = User(
                id=admin_uid,
                username="admin",
                password_hash="firebase_managed",
                balance=10000.0,
                is_admin=True,
                is_blacklisted=False,
                firebase_uid=admin_uid
            )
            await users_ref.document(admin_uid).set(admin_user.model_dump(exclude={"id"}))
            log.info("✅ Admin user created: username='admin'")
        else:
            if not (admin_doc.to_dict() or {}).get("is_admin"):
                await users_ref.document(admin_uid).update({"is_admin": True})
            log.info("✅ Admin user verified: admin")

    except Exception as e:
        log.warning("⚠️ Admin user setup error: %s", e)


    # Start market data engine
    log.info("🔄 Starting market data engine...")
    asyncio.create_task(start_ref_engine(DEFAULT_SYMBOLS, fast_tick=3.0, official_period=180))
    log.info("✅ Market data engine started")

    # Reload open orders from Firestore into in-memory order book
    try:
        log.info("🔄 Reloading open orders from Firestore...")
        open_orders_q = db_module.db.collection("orders").where("status", "==", "OPEN")
        open_order_docs = await open_orders_q.get()
        loaded_count = 0
        for doc in open_order_docs:
            o = doc.to_dict()
            symbol = o.get("symbol", "")
            if not symbol:
                continue
            remaining_qty = Decimal(o.get("qty", "0")) - Decimal(o.get("filled_qty", "0"))
            if remaining_qty <= 0:
                continue
            book = books[symbol]
            order = BookOrder(
                id=o.get("order_id", doc.id),
                user_id=o.get("user_id", ""),
                side=o.get("side", "BUY"),
                price=Decimal(o.get("price", "0")),
                qty=remaining_qty,
                orig_qty=Decimal(o.get("qty", "0")),
            )
            if order.side == "BUY":
                from collections import deque
                book.bids.setdefault(order.price, deque()).append(order)
            else:
                from collections import deque
                book.asks.setdefault(order.price, deque()).append(order)
            loaded_count += 1
        log.info("✅ Reloaded %d open orders into memory", loaded_count)
    except Exception as e:
        log.warning("⚠️ Failed to reload open orders: %s", e)

    # Start market maker bot
    log.info("🔄 Starting market maker bot...")
    asyncio.create_task(
        start_market_maker(DEFAULT_SYMBOLS, broadcast_fn=_broadcast, fill_handler=_bot_fill_handler)
    )
    log.info("✅ Market maker bot started")

    # Read the trade history once, in the background, for P&L and the leaderboard.
    ledger.start_loading()

    log.info("=" * 60)
    log.info("✅ AlphaBook Started Successfully!")
    log.info("=" * 60)

    yield  # Application runs here

    # Shutdown: write any live-game changes still on their way to Firestore.
    from app import live
    try:
        await live.flush_all()
    except Exception as e:
        log.error("Could not flush live games: %s", e)
    from app.db import close_firestore
    await close_firestore()
    log.info("Firestore connection closed")


# No public API docs: /docs, /redoc and /openapi.json would map every endpoint.
app = FastAPI(title="AlphaBook", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


class _StaticCacheControl:
    """Force browsers to revalidate static assets (cheap 304s via ETag).

    Without an explicit Cache-Control, browsers apply heuristic caching to
    long-unchanged files, so users keep running stale JS after deploys.
    Plain ASGI, and it only looks at /static/, so polls pay nothing for it.
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/static/"):
            return await self.inner(scope, receive, send)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"cache-control"]
                message = {**message, "headers": headers + [(b"cache-control", b"no-cache")]}
            await send(message)
        await self.inner(scope, receive, send_wrapper)


app.add_middleware(_StaticCacheControl)


class _SecurityHeaders:
    """Headers every response carries unless it already set its own: no
    framing by other sites (our own pages may frame our CVs), no MIME
    sniffing, no plugins, no <base> hijack, and only the origin in the
    Referer sent to other sites. Plain ASGI, so it costs polls nothing."""

    HEADERS = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"SAMEORIGIN"),
        (b"content-security-policy", b"frame-ancestors 'self'; object-src 'none'; base-uri 'self'"),
        (b"referrer-policy", b"strict-origin-when-cross-origin"),
    ]

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                have = {k.lower() for k, _ in headers}
                headers += [(k, v) for k, v in self.HEADERS if k not in have]
                message = {**message, "headers": headers}
            await send(message)
        await self.inner(scope, receive, send_wrapper)


app.add_middleware(_SecurityHeaders)


class _AdminChangesClearCaches:
    """Anything an admin changes (a suspension, a role, a market paused or
    deleted) takes effect at once: after every admin write the short caches
    that could be holding the old state are dropped. Plain ASGI."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope.get("method") in ("GET", "HEAD")
                or not scope.get("path", "").startswith("/admin")):
            return await self.inner(scope, receive, send)
        try:
            await self.inner(scope, receive, send)
        finally:
            clear_short_caches()


def clear_short_caches() -> None:
    from app import auth as auth_module
    auth_module.forget_users()
    forget_market()
    admin._game_values = (0.0, {})


app.add_middleware(_AdminChangesClearCaches)
# Outermost, so an overloaded server turns polls away before doing any work.
from app.overload import OverloadMiddleware, router as overload_router  # noqa: E402
app.add_middleware(OverloadMiddleware)

DEFAULT_SYMBOLS: List[str] = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"]
TOP_DEPTH: int = 10

subscribers: Dict[str, Set[WebSocket]] = defaultdict(set)

positions: Dict[str, Dict[str, Dict[str, Decimal]]] = defaultdict(
    lambda: defaultdict(lambda: {"qty": Decimal("0"), "avg": Decimal("0"), "realized": Decimal("0")})
)

# user_id → display name, for the recent-trades tape
_username_cache: Dict[str, str] = {MM_BOT_USER_ID: "Market Bot"}


async def _resolve_username(user_id: str) -> str:
    name = _username_cache.get(user_id)
    if name:
        return name
    try:
        doc = await db_module.db.collection("users").document(user_id).get()
        name = (doc.to_dict() or {}).get("username") if doc.exists else None
    except Exception:
        name = None
    name = name or f"user-{user_id[:6]}"
    _username_cache[user_id] = name
    return name

class NewsOut(BaseModel):
    id: str # ObjectId string
    content: str
    created_at: dt.datetime

    class Config:
        from_attributes = True

# Every open trading page asks for the news every few seconds; one read per
# NEWS_CACHE_SECONDS serves all of them.
NEWS_CACHE_SECONDS = 5
_news_cache: Dict[int, tuple] = {}


@app.get("/news", response_model=List[NewsOut])
async def get_news(limit: int = 20):
    limit = max(1, min(int(limit), 100))
    hit = _news_cache.get(limit)
    if hit and time.monotonic() - hit[0] < NEWS_CACHE_SECONDS:
        return hit[1]
    news_ref = db_module.db.collection("market_news").order_by("created_at", direction=firestore_module.Query.DESCENDING).limit(limit)
    docs = await news_ref.get()
    items = []
    for d in docs:
        data = d.to_dict()
        # id is not in data usually if we dont put it there
        items.append(NewsOut(id=d.id, **data))
    _news_cache[limit] = (time.monotonic(), items)
    return items

# Startup logic is handled by the lifespan context manager above.


# ---- Bot fill handler (market maker → Firestore) ----
async def _bot_fill_handler(symbol: str, fills: list) -> None:
    """
    Called by the market maker when it sweeps a stale user order.
    Records the trade in Firestore and updates in-memory positions.
    Also marks the swept user order as FILLED in Firestore.
    """
    if not fills:
        return
    save_before, save_mark = _queue_save(symbol)
    try:
        batch = db_module.db.batch()
        saved_trades = []
        for tr in fills:
            px: Decimal = tr["price"]
            q: Decimal  = tr["qty"]
            buyer_id   = str(tr["buyer_id"])
            seller_id  = str(tr["seller_id"])

            # Trade record
            trade_id = str(uuid.uuid4())
            trade = DBTrade(
                symbol=symbol,
                buyer_id=buyer_id,
                seller_id=seller_id,
                price=str(px),
                qty=str(q),
                buy_order_id="",
                sell_order_id="",
                created_at=dt.datetime.utcnow(),
            )
            batch.set(
                db_module.db.collection("trades").document(trade_id),
                trade.model_dump(exclude={"id"}),
            )
            saved_trades.append((trade_id, symbol, buyer_id, seller_id, px, q))

            # Sync the user order's Firestore record. Sweeps take the whole
            # remaining quantity; bot prints may take only part of it.
            maker_oid = tr.get("maker_order_id")
            if maker_oid:
                remaining = tr.get("maker_remaining", Decimal("0"))
                orig = tr.get("maker_orig_qty", q)
                order_update = {
                    "filled_qty": str(orig - remaining),
                    "updated_at": dt.datetime.utcnow(),
                }
                if remaining <= 0:
                    order_update["status"] = "FILLED"
                order_ref = db_module.db.collection("orders").document(maker_oid)
                batch.set(order_ref, order_update, merge=True)   # a missing record can't sink the trades

            # Update in-memory positions
            _apply_buy(positions[buyer_id][symbol], px, q)
            _apply_sell(positions[seller_id][symbol], px, q)

            # Recent-trades tape
            trade_tape.record(
                symbol,
                price=px, qty=q,
                buyer_name=await _resolve_username(buyer_id),
                seller_name=await _resolve_username(seller_id),
                taker_side=tr.get("taker_side"),
                kind="sweep" if "taker_side" not in tr else "user",
            )

        if save_before is not None:
            await save_before
        await batch.commit()
        me_module.trades_changed()
        for t in saved_trades:
            ledger.record(*t)
        log.info("[MM] Recorded %d sweep fill(s) for %s", len(fills), symbol)
    except Exception:
        import traceback
        log.error("[MM] fill_handler error for %s:\n%s", symbol, traceback.format_exc())
    finally:
        _save_done(symbol, save_mark)


# ---- PnL helpers ----
def _apply_buy(pos: Dict[str, Decimal], price: Decimal, qty: Decimal):
    q, avg, realized = pos["qty"], pos["avg"], pos["realized"]
    if q >= 0:
        new_q = q + qty
        pos["avg"] = (avg * q + price * qty) / new_q if new_q != 0 else Decimal("0")
        pos["qty"] = new_q
    else:
        close = min(qty, -q)
        pos["realized"] = realized + (avg - price) * close
        q += qty
        pos["qty"] = q
        if q > 0:
            pos["avg"] = price       # flipped to long: basis is this trade's price
        elif q == 0:
            pos["avg"] = Decimal("0")
        # still short after a partial cover: keep the original short avg


def _apply_sell(pos: Dict[str, Decimal], price: Decimal, qty: Decimal):
    q, avg, realized = pos["qty"], pos["avg"], pos["realized"]
    if q <= 0:
        new_q = q - qty
        pos["avg"] = (avg * (-q) + price * qty) / (-new_q) if new_q != 0 else Decimal("0")
        pos["qty"] = new_q
    else:
        close = min(qty, q)
        pos["realized"] = realized + (price - avg) * close
        q -= qty
        pos["qty"] = q
        if q < 0:
            pos["avg"] = price       # flipped to short: basis is this trade's price
        elif q == 0:
            pos["avg"] = Decimal("0")
        # still long after a partial close: keep the original long avg


def _metrics_for(user_id: str):
    from app.market_data import get_last
    out = {}
    for sym, p in positions[user_id].items():
        ref = get_last(sym)
        qty, avg, realized = p["qty"], p["avg"], p["realized"]
        unreal = Decimal("0") if ref is None or qty == 0 else (Decimal(str(ref)) - avg) * qty
        total = realized + unreal
        out[sym] = {
            "position": str(qty),
            "avg_price": str(avg),
            "delta": str(qty),
            "realized": str(realized),
            "unrealized": str(unreal),
            "total_pnl": str(total),
            "ref": ref,
        }
    return out


# ---- Pages ----
@app.get("/profile", include_in_schema=False)
async def profile_page(request: Request):
    return templates.TemplateResponse("profile.html", {"request": request})


@app.get("/leaderboard", include_in_schema=False)
async def leaderboard_page(request: Request):
    return templates.TemplateResponse(
        "leaderboard.html",
        {"request": request, "app_name": "AlphaBook"},
    )


async def _optional_user(request: Request):
    """Current user if signed in, else None — the board is readable by anyone."""
    from app.auth import _user_from_request
    try:
        return await _user_from_request(request, None)     # remembered, like every sign-in
    except Exception:
        return None


@app.get("/api/leaderboard")
async def api_leaderboard(request: Request, limit: int = 100):
    """Overall standings plus a board per mode."""
    limit = max(1, min(int(limit), 500))   # never the whole player list in one go
    from app import scores

    scores.sync_market_sim_soon()      # in the background: never on this request
    data = await scores.leaderboard()
    me = await _optional_user(request)
    my_id = str(me.id) if me else None

    # A player's own coaching and result history are private to their profile;
    # the public board carries ratings only.
    PRIVATE = ("last_feedback", "recent")

    def public(d):
        return {k: v for k, v in d.items() if k not in PRIVATE}

    def trim(rows):
        out = []
        for r in rows[:limit]:
            row = public(r)
            row["is_me"] = bool(my_id) and row.get("user_id") == my_id
            # Exact strategy figures are the player's own; everyone else gets
            # the style and a coarse read, nothing precise enough to copy.
            if not row["is_me"] and "strategy" in row:
                row["strategy"] = scores.public_strategy_summary(row["strategy"])
            if isinstance(row.get("ratings"), dict):
                row["ratings"] = {m: public(v) for m, v in row["ratings"].items()}
                if not row["is_me"]:
                    for v in row["ratings"].values():
                        if "strategy" in v:
                            v["strategy"] = scores.public_strategy_summary(v["strategy"])
            out.append(row)
        return out

    overall = trim(data["players"])
    my_row = next((r for r in data["players"] if r["user_id"] == my_id), None) if my_id else None

    return {
        "modes": data["modes"],
        "min_games_full": data["min_games_full"],
        "overall": overall,
        "mode_boards": {k: trim(v) for k, v in data["mode_boards"].items()},
        "total_players": len(data["players"]),
        "me": (trim([my_row])[0] if my_row else None),
        "signed_in": bool(my_id),
    }


@app.get("/api/me/rewards")
async def api_my_rewards(user: User = Depends(current_user)):
    """Streak, XP, level and badges. Also registers today's visit."""
    from app import competitions as comp_mod
    from app import rewards
    from app import scores

    uid = str(user.id)

    async def competitions_entered() -> int:
        try:        # just the ones this player is in, and only their ids
            query = db_module.db.collection(comp_mod.COLLECTION).where(
                filter=FieldFilter("entrants", "array_contains", uid)).select(["status"])
            return len(await query.get())
        except Exception:
            return 0

    # Three separate trips to the database: taken together, not in turn.
    daily, card, played = await asyncio.gather(
        rewards.touch_daily(uid), scores.scorecard(uid), competitions_entered())

    data = await rewards.summary(str(user.id), scorecard=card, competitions=played)
    data["daily"] = daily
    return data


@app.get("/api/me/scorecard")
async def api_my_scorecard(user: User = Depends(current_user)):
    """This player's ratings across every mode, with written feedback."""
    from app import scores

    scores.sync_market_sim_soon()      # in the background: never on this request
    return await scores.scorecard(str(user.id))


@app.get("/about", include_in_schema=False)
async def about_page(request: Request):
    import datetime
    return templates.TemplateResponse(
        "about.html",
        {"request": request, "app_name": "AlphaBook", "year": datetime.date.today().year},
    )


@app.get("/faq", include_in_schema=False)
async def faq_page(request: Request):
    return templates.TemplateResponse("faq.html", {"request": request, "app_name": "AlphaBook"})


@app.get("/", include_in_schema=False)
async def home(request: Request):
    from app.models import CustomGame

    # Firestore: CustomGame
    games_ref = db_module.db.collection("custom_games")
    q = games_ref.where(filter=FieldFilter("is_active", "==", True)).where(filter=FieldFilter("is_visible", "==", True))
    docs = await q.get()
    
    games = [CustomGame(id=d.id, **d.to_dict()) for d in docs]

    # Build a map of symbol → raw game_type from Firestore (before Pydantic defaults)
    raw_game_types = {}
    for d in docs:
        data = d.to_dict()
        raw_game_types[data.get("symbol", "")] = data.get("game_type")  # None if not in Firestore

    # Group games by game_type
    game_groups = {"market": [], "5os": [], "other": []}
    for game in games:
        gtype = raw_game_types.get(game.symbol)
        # If no game_type stored in Firestore, infer: GAME* symbols are custom games, others are stocks
        if not gtype:
            gtype = "other" if game.symbol.startswith("GAME") else "market"
        if gtype not in game_groups:
            gtype = "other"
        game_groups[gtype].append({
            "symbol": game.symbol,
            "name": game.name,
            "instructions": game.instructions,
        })

    # Always include a 5Os placeholder entry
    if not game_groups["5os"]:
        game_groups["5os"].append({
            "symbol": "__5OS__",
            "name": "5Os",
            "instructions": "",
            "coming_soon": True,
        })

    # Flat symbols list still needed for /trade routes & price fetching
    symbols = [game.symbol for game in games]

    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "app_name": "AlphaBook",
            "symbols": symbols,
            "symbols_json": json.dumps(symbols).replace("<", "\\u003c"),
            "game_groups_json": json.dumps(game_groups).replace("<", "\\u003c"),
            "depth": TOP_DEPTH,
        },
    )


@app.get("/market", include_in_schema=False)
async def market_page(request: Request):
    """Market Simulation page showing all stocks with order books."""
    from app.models import CustomGame

    games_ref = db_module.db.collection("custom_games")
    q = games_ref.where(filter=FieldFilter("is_active", "==", True)).where(filter=FieldFilter("is_visible", "==", True))
    docs = await q.get()

    games = [CustomGame(id=d.id, **d.to_dict()) for d in docs]

    # Build raw game_type map
    raw_game_types = {}
    for d in docs:
        data = d.to_dict()
        raw_game_types[data.get("symbol", "")] = data.get("game_type")

    # Filter to market-type games only (not GAME* custom games)
    market_games = []
    for game in games:
        gtype = raw_game_types.get(game.symbol)
        if not gtype:
            gtype = "other" if game.symbol.startswith("GAME") else "market"
        if gtype == "market":
            market_games.append({
                "symbol": game.symbol,
                "name": game.name,
            })

    symbols = [g["symbol"] for g in market_games]

    return templates.TemplateResponse(
        "market.html",
        {
            "request": request,
            "app_name": "AlphaBook",
            "symbols": symbols,
            "symbols_json": json.dumps(symbols).replace("<", "\\u003c"),
            "market_games_json": json.dumps(market_games).replace("<", "\\u003c"),
            "depth": TOP_DEPTH,
        },
    )


@app.get("/trade/{symbol}", include_in_schema=False)
async def trade_page(symbol: str, request: Request, tutorial: bool = False):
    """Individual trading page for a specific custom game symbol.

    ?tutorial=1 renders the exact same order-book interface — no markup or
    matching-engine change — and additionally loads tutorial_level.js, a
    paced, spotlighted walkthrough for first-time players (see that file).
    """
    from app.models import CustomGame

    symbol = symbol.upper()
    
    
    # Firestore
    games_ref = db_module.db.collection("custom_games")
    q = games_ref.where(filter=FieldFilter("symbol", "==", symbol)).limit(1)
    docs = await q.get()
    
    game = None
    if docs:
        d = docs[0]
        # Check active/visible manually or add to query if we have composite index
        g_data = d.to_dict()
        if g_data.get("is_active") and g_data.get("is_visible"):
             game = CustomGame(id=d.id, **g_data)

    if not game:
        raise HTTPException(status_code=404, detail=f"Symbol {symbol} not found")

    is_custom_game = True
    game_info = {
        "name": game.name,
        "instructions": game.instructions
    }

    return templates.TemplateResponse(
        "trading.html",
        {
            "request": request,
            "app_name": "AlphaBook",
            "symbol": symbol,
            "depth": TOP_DEPTH,
            "is_custom_game": is_custom_game,
            "game_info": game_info,
            "tutorial_mode": tutorial,
        },
    )



# ---- Utils ----
@app.get("/symbols")
async def get_symbols():
    """Get all available symbols (only visible custom games)."""

    # Firestore
    games_ref = db_module.db.collection("custom_games")
    q = games_ref.where("is_active", "==", True).where("is_visible", "==", True)
    docs = await q.get()
    
    symbols = [d.get("symbol") for d in docs]
    return {"symbols": symbols}



@app.get("/health")
def health():
    return {"ok": True}


@app.get("/reference/{symbol}", response_model=PriceOut)
def get_reference(symbol: str):
    market_data_refresh(symbol)
    return PriceOut(symbol=symbol, price=get_ref_price(symbol))


@app.get("/api/market/live")
async def market_live(symbols: str = "", history: int = 0):
    """Everything the Market Simulation lobby animates, in one poll and all
    from memory: each market's live price, best bid/ask, previous close and
    (with ``history=1``) its last 20 minutes, plus the latest trades across
    every market. Polling it also drives the price engine and the market
    maker, the way /book does, so prices move while anyone is watching."""
    from app import market_data
    wanted = [s.strip().upper() for s in symbols.split(",") if s.strip()][:40]
    out, trades = {}, []
    for sym in wanted:
        if not _known_book(sym):
            continue
        market_data_refresh(sym)
        await market_maker.request_tick(sym)
        snap = books[sym].snapshot(depth=1)
        bid = float(snap["bids"][0]["px"]) if snap.get("bids") else None
        ask = float(snap["asks"][0]["px"]) if snap.get("asks") else None
        ref = get_ref_price(sym)
        row = {
            "bid": bid, "ask": ask,
            "price": (bid + ask) / 2 if bid is not None and ask is not None else ref,
            "prev_close": market_data.prev_close(sym),
        }
        if history:
            row["history"] = [round(p, 4) for _, p in market_data.history(sym)]
        out[sym] = row
        for t in trade_tape.get_tape(sym, 8):
            trades.append({"symbol": sym, "ts": t["ts"], "price": t["price"], "qty": t["qty"],
                           "side": t.get("side")})
    trades.sort(key=lambda t: t["ts"], reverse=True)
    return {"markets": out, "trades": trades[:14], "market_open": market_data.us_market_open()}


@app.get("/api/market/quotes")
def market_quotes():
    """Where each stock's price comes from, for the Market Simulation page:
    the last real quote, its source and time, and whether the US market is
    open. Reading this never fetches anything; the book polling does."""
    from app import market_data
    quotes = [market_data.quote_status(s) for s in DEFAULT_SYMBOLS]
    return {"market_open": market_data.us_market_open(), "quotes": quotes}


# Looking at a book creates it, so anyone could otherwise fill memory with
# books for made-up symbols: a new one is only made up to this many.
MAX_BOOKS = 500


def _known_book(sym: str) -> bool:
    return sym in books or (len(sym) <= 32 and len(books) < MAX_BOOKS)


@app.get("/book/{symbol}")
async def get_book(symbol: str):
    # Advance the price engine and market maker opportunistically: on Cloud
    # Run, background loops are CPU-throttled between requests, so the
    # frontend's book polling is what actually drives the simulation.
    sym = symbol.upper()
    if not _known_book(sym):
        raise HTTPException(404, "No such market")
    market_data_refresh(sym)
    await market_maker.request_tick(sym)
    return books[sym].snapshot(depth=TOP_DEPTH)


@app.get("/trades/{symbol}")
async def recent_trades(symbol: str, limit: int = 40):
    """Recent executions for a symbol, newest first, with display names."""
    sym = symbol.upper()

    # First request after a restart: seed the tape from Firestore history
    if trade_tape.needs_seed(sym):
        trade_tape.mark_seeded(sym)
        try:
            q = db_module.db.collection("trades") \
                .order_by("created_at", direction=firestore_module.Query.DESCENDING) \
                .limit(200)
            docs = await q.get()
            rows = []
            for d in docs:
                data = d.to_dict()
                if data.get("symbol") != sym:
                    continue
                rows.append(data)
                if len(rows) >= 30:
                    break
            for data in reversed(rows):   # oldest first so the deque ends newest
                created = data.get("created_at")
                ts_ms = int(created.timestamp() * 1000) if created else None
                trade_tape.record(
                    sym,
                    price=float(data.get("price") or 0),
                    qty=float(data.get("qty") or 0),
                    buyer_name=await _resolve_username(data.get("buyer_id", "")),
                    seller_name=await _resolve_username(data.get("seller_id", "")),
                    kind="history",
                    ts_ms=ts_ms,
                )
        except Exception:
            log.warning("Failed to seed trade tape for %s", sym, exc_info=True)

    return {"symbol": sym, "trades": trade_tape.get_tape(sym, limit=max(1, min(limit, 100)))}


# ---- Auth protected ----
@app.get("/me/metrics")
def me_metrics(user: User = Depends(current_user)):
    return {"user": user.username, "metrics": _metrics_for(user.id)}


# ---------- OPEN ORDERS ----------
@app.get("/me/orders", include_in_schema=False)
async def me_orders(user: User = Depends(current_user)):
    """Return OPEN orders for this user from the database."""
    # Note: user.id is ObjectId, so we cast to str if needed or check how it's stored
    # In User model id is standard _id. In Order model user_id is indexed str (from `app/models.py`)
    
    orders_ref = db_module.db.collection("orders")
    # Filter by user_id and status
    q = orders_ref.where("user_id", "==", str(user.id)).where("status", "==", "OPEN").order_by("created_at", direction=firestore_module.Query.DESCENDING)
    docs = await q.get()

    rows = []
    for d in docs:
        o_data = d.to_dict()
        # Ensure we handle fields correctly
        rows.append({
            "id": o_data.get("order_id"),
            "symbol": o_data.get("symbol"),
            "side": o_data.get("side"),
            "price": float(o_data.get("price")),
            "qty": float(o_data.get("qty")),
            "filled_qty": float(o_data.get("filled_qty", 0)),
            "status": o_data.get("status"),
            "created_at": o_data.get("created_at").isoformat() if o_data.get("created_at") else "",
        })

    return rows

@app.delete("/orders/{order_id}", include_in_schema=False)
async def cancel_order(
        order_id: str,
        user: User = Depends(current_bot_user)
):
    """
    Cancel one of the user's orders from both memory and database.

    When the related CustomGame is paused, cancellation is NOT allowed.
    """
    # The order's record is stored under its own id: one direct read.
    ref = db_module.db.collection("orders").document(order_id)
    doc = await ref.get()
    db_order_data = doc.to_dict() if doc.exists else None
    if (not db_order_data or db_order_data.get("user_id") != str(user.id)
            or db_order_data.get("status") != "OPEN"):
        raise HTTPException(status_code=404, detail="Order not found")

    symbol = db_order_data.get("symbol").upper()

    market = await _market_for(symbol)
    if market and market.get("is_paused"):
        raise HTTPException(
            status_code=403,
            detail="Trading for this game is currently paused; orders cannot be cancelled."
        )

    # Out of the book first, then the record, in turn with the market's other saves.
    async with locks[symbol]:
        books[symbol].cancel(order_id, user_id=str(user.id))
        save_before, save_mark = _queue_save(symbol)
    try:
        if save_before is not None:
            await save_before
        await ref.set({"status": "CANCELED", "updated_at": dt.datetime.utcnow()}, merge=True)
    finally:
        _save_done(symbol, save_mark)

    return {"ok": True, "status": "CANCELED"}

from app.algo_ratelimit import RateLimiter  # noqa: E402
_order_limiter = RateLimiter(rate=5.0, burst=20.0)

# A market's settings (active, visible, paused) are looked up on every order
# and cancel. They change rarely, and only through the admin page, which
# calls forget_market(): so they're kept a few seconds, not re-read each time.
MARKET_CACHE_SECONDS = 15.0
_market_cache: Dict[str, tuple] = {}


async def _market_for(symbol: str) -> Optional[dict]:
    hit = _market_cache.get(symbol)
    if hit and time.monotonic() - hit[0] < MARKET_CACHE_SECONDS:
        return hit[1]
    docs = await db_module.db.collection("custom_games").where("symbol", "==", symbol).limit(1).get()
    data = docs[0].to_dict() if docs else None
    if len(_market_cache) > 500:
        _market_cache.clear()
    _market_cache[symbol] = (time.monotonic(), data)
    return data


# Saves for one market reach the database in the order the book matched
# them. Each save waits for the one before it (queued under the book lock,
# awaited outside it), so a later trade can never be overwritten by an
# earlier one's order record landing late, and the book itself never waits
# on the database.
_save_tail: Dict[str, asyncio.Future] = {}


def _queue_save(symbol: str):
    """Take the next place in ``symbol``'s save queue. Returns (the save to
    wait for, or None; this save's own marker to pass to _save_done)."""
    prev = _save_tail.get(symbol)
    mine = asyncio.get_running_loop().create_future()
    _save_tail[symbol] = mine
    return prev, mine


def _save_done(symbol: str, mine: asyncio.Future) -> None:
    if not mine.done():
        mine.set_result(None)
    if _save_tail.get(symbol) is mine:
        del _save_tail[symbol]


def forget_market(symbol: Optional[str] = None) -> None:
    if symbol is None:
        _market_cache.clear()
    else:
        _market_cache.pop(symbol, None)


@app.post("/orders", response_model=Ack)
async def submit_order(
        order_in: OrderIn,
        user: User = Depends(current_bot_user)
):
    log.debug("submit_order start. Sym=%s Side=%s Ux=%s", order_in.symbol, order_in.side, user.username)
    # Every order is a few database writes, and a bot can loop: a steady 5 a
    # second per person (bursts of 20) is far beyond clicking speed.
    if not _order_limiter.allow(str(user.id)):
        raise HTTPException(429, "Too many orders. Slow down a little.",
                            headers={"Retry-After": str(max(1, int(_order_limiter.retry_after(str(user.id)) + 1)))})
    symbol = order_in.symbol.upper()

    # Only allow trading on defined custom games
    cg_data = await _market_for(symbol)
    if cg_data is None:
        raise HTTPException(status_code=404, detail="Symbol is not tradable.")

    if not cg_data.get("is_active"):
        raise HTTPException(status_code=403, detail="This game is not active.")
    if not cg_data.get("is_visible"):
        raise HTTPException(status_code=403, detail="This game is hidden by the administrator.")
    if cg_data.get("is_paused"):
        raise HTTPException(status_code=403, detail="Trading for this game is currently paused.")

    book = books[symbol]
    lock = locks[symbol]

    order_id = str(uuid.uuid4())

    db_order = DBOrder(
        order_id=order_id,
        user_id=str(user.id),
        symbol=symbol,
        side=order_in.side,
        price=str(order_in.price), # Cast to str
        qty=str(order_in.qty), # Cast to str
        filled_qty="0",
        status="OPEN",
        created_at=dt.datetime.utcnow()
    )
    # The order's record is saved once, after matching, in the same batch as
    # its trades (below): one database round trip per order, not three, and
    # all or nothing.

    # Create in-memory order
    order = BookOrder(
        id=order_id,
        user_id=str(user.id),
        side=order_in.side,
        price=Decimal(order_in.price),
        qty=Decimal(order_in.qty),
        orig_qty=Decimal(order_in.qty),
        ts=int(time.time() * 1000),
    )

    # Match in order book
    log.debug("Acquiring lock for %s...", symbol)
    async with lock:
        fills = book.add(order)
        snap = book.snapshot(depth=TOP_DEPTH)
        save_before, save_mark = _queue_save(symbol)
    log.debug("Lock released. Fills: %d", len(fills))

    # Record trades in database
    total_filled = Decimal("0")
    
    # Batch write for trades?
    log.debug("Starting batch write for %d fills...", len(fills))
    batch = db_module.db.batch()
    saved_trades = []        # for the in-memory ledger, once the batch is in

    for tr in fills:
        px, q = tr["price"], tr["qty"]
        buyer_id, seller_id = str(tr["buyer_id"]), str(tr["seller_id"])
        maker_oid = tr.get("maker_order_id", "")

        # Save trade to database
        trade_id = str(uuid.uuid4())
        trade = DBTrade(
            symbol=symbol,
            buyer_id=buyer_id,
            seller_id=seller_id,
            price=str(px),
            qty=str(q),
            buy_order_id=order_id if order_in.side == "BUY" else maker_oid,
            sell_order_id=order_id if order_in.side == "SELL" else maker_oid,
            created_at=dt.datetime.utcnow()
        )
        trade_ref = db_module.db.collection("trades").document(trade_id)
        batch.set(trade_ref, trade.model_dump(exclude={"id"}))
        saved_trades.append((trade_id, symbol, buyer_id, seller_id, px, q))

        # Keep the resting (maker) order's Firestore record in sync.
        # Bot orders live only in memory and have no DB record.
        if maker_oid and tr.get("maker_user_id") != MM_BOT_USER_ID:
            maker_filled = tr["maker_orig_qty"] - tr["maker_remaining"]
            maker_update = {
                "filled_qty": str(maker_filled),
                "updated_at": dt.datetime.utcnow(),
            }
            if tr["maker_remaining"] <= 0:
                maker_update["status"] = "FILLED"
            # merge, not update: a maker order whose record is missing mustn't
            # fail the whole batch and lose the trades with it.
            batch.set(db_module.db.collection("orders").document(maker_oid), maker_update, merge=True)

        # Update positions
        # Ensure positions exist
        if buyer_id not in positions: positions[buyer_id] = defaultdict(lambda: {"qty": Decimal("0"), "avg": Decimal("0"), "realized": Decimal("0")})
        if seller_id not in positions: positions[seller_id] = defaultdict(lambda: {"qty": Decimal("0"), "avg": Decimal("0"), "realized": Decimal("0")})
        
        _apply_buy(positions[buyer_id][symbol], px, q)
        _apply_sell(positions[seller_id][symbol], px, q)

        # Recent-trades tape (taker side = this order's side)
        trade_tape.record(
            symbol,
            price=px, qty=q,
            buyer_name=await _resolve_username(buyer_id),
            seller_name=await _resolve_username(seller_id),
            taker_side=order_in.side,
            kind="user",
        )

        total_filled += q

    # The taker's own order record goes in the same batch as its trades: all
    # or nothing, so a crash can't leave trades saved against an order that
    # still reads OPEN (and would be reloaded and filled again on restart).
    order_doc = db_order.model_dump(exclude={"id"})
    order_doc["filled_qty"] = str(total_filled)
    order_doc["updated_at"] = dt.datetime.utcnow()
    if total_filled >= Decimal(order_in.qty):
        order_doc["status"] = "FILLED"
    batch.set(db_module.db.collection("orders").document(order_id), order_doc)

    try:
        if save_before is not None:
            await save_before
        await batch.commit()
    except Exception:
        # Not saved: whatever is still resting mustn't stay live in the book.
        log.exception("Order %s for %s could not be saved", order_id, symbol)
        async with lock:
            book.cancel(order_id, user_id=str(user.id))
        raise HTTPException(503, "That order couldn't be saved. Please try again.")
    finally:
        _save_done(symbol, save_mark)
    log.debug("Batch committed for %s", symbol)
    if saved_trades:
        me_module.trades_changed()
        for t in saved_trades:
            ledger.record(*t)

    # Update mid hint for ref price
    try:
        bids = snap.get("bids", [])
        asks = snap.get("asks", [])
        if bids and asks:
            bb = float(bids[0]["px"])
            aa = float(asks[0]["px"])
            set_hint_mid(symbol, (bb + aa) / 2.0)
    except Exception:
        pass

    # Broadcast update
    await _broadcast(symbol, {
        "type": "snapshot",
        "symbol": symbol,
        "book": snap,
        "ref_price": get_ref_price(symbol),
    })
    
    log.debug("Submitting ACK for order %s", order.id)
    return Ack(
        order_id=order.id,
        trades=[{
            "px": str(t["price"]),
            "qty": str(t["qty"]),
            "buyer": t["buyer_id"],
            "seller": t["seller_id"]
        } for t in fills],
        snapshot=snap,
    )


# ---- WebSocket ----
@app.websocket("/ws/book/{symbol}")
async def ws_book(ws: WebSocket, symbol: str):
    if not _known_book(symbol):
        await ws.close(code=1008)
        return
    await ws.accept()
    subscribers[symbol].add(ws)
    await ws.send_json({
        "type": "snapshot",
        "symbol": symbol,
        "book": books[symbol].snapshot(depth=TOP_DEPTH),
        "ref_price": get_ref_price(symbol),
    })
    try:
        while True:
            await asyncio.sleep(3600)
    except WebSocketDisconnect:
        pass
    finally:
        subscribers[symbol].discard(ws)


async def _broadcast(symbol: str, payload: dict):
    dead = []
    for ws in list(subscribers[symbol]):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        subscribers[symbol].discard(ws)


# ---- Auth routes ----
# ---- Auth routes ----
app.include_router(auth_router)
app.include_router(me_router)
app.include_router(admin.router)
app.include_router(overload_router)

from app import fiveos
app.include_router(fiveos.router)

from app import headline
app.include_router(headline.router)

from app import poker_auction
app.include_router(poker_auction.router)

from app import mental_math
app.include_router(mental_math.router)

from app import approx
app.include_router(approx.router)

from app import market_sim_py
app.include_router(market_sim_py.router)


from app import risks
app.include_router(risks.router)

from app import crash_ledger
app.include_router(crash_ledger.router)

from app import toxic_flow
app.include_router(toxic_flow.router)

from app import lone_bid
app.include_router(lone_bid.router)

from app import dark_pool
app.include_router(dark_pool.router)

from app import interview_oa
app.include_router(interview_oa.router)

from app import competitions
app.include_router(competitions.router)

from app import recruiters
app.include_router(recruiters.router)

from app import learning_routes
app.include_router(learning_routes.router)

from app import applications
app.include_router(applications.router)

from app import events
app.include_router(events.router)

from app import bootcamp
app.include_router(bootcamp.router)
from app import archive  # noqa: E402
app.include_router(archive.router)

from app import guides
app.include_router(guides.router)

