from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from firebase_admin import auth as fb_auth
from app import db as db_module
from app import live
from app import gcal
from app import mailer
from app import membership as mb
from app import scores
from app.auth import current_user
from app.models import User, Trade, CustomGame, MarketNews
from fastapi.templating import Jinja2Templates
from pathlib import Path
from pydantic import BaseModel
import asyncio
import datetime as dt
import io
import logging
import uuid
from decimal import Decimal
from typing import Dict, Optional

log = logging.getLogger("uvicorn.error")

router = APIRouter()
BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


GAME_COLLECTIONS = {
    "custom":        "custom_games",
    "fiveos":        "fiveos_games",
    "headline":      "headline_games",
    "poker_auction": "poker_auction_games",
    "mental_math":   "mental_math_games",
}

GAME_TYPE_LABELS = {
    "custom":        "Custom",
    "fiveos":        "5Os",
    "headline":      "Headline",
    "poker_auction": "Poker Auction",
    "mental_math":   "Mental Math",
}


def _collection_for(game_type: str) -> str:
    coll = GAME_COLLECTIONS.get(game_type)
    if not coll:
        raise HTTPException(status_code=404, detail=f"Unknown game type: {game_type}")
    return coll


def require_admin(user: User = Depends(current_user)):
    """Dependency to check if user is admin"""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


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


async def calculate_all_user_stats() -> tuple[Dict[str, float], Dict[str, int]]:
    """
    Single pass over all trades (in chronological order) to compute every
    user's P&L and trade count at once, instead of re-querying per user.
    Custom games are marked to their expected value; stocks to the live ref price.
    """
    from app.market_data import get_ref_price

    # Expected values for custom games
    g_docs = await db_module.db.collection("custom_games").get()
    game_expected_values = {}
    for d in g_docs:
        data = d.to_dict()
        sym = data.get("symbol")
        if sym:
            game_expected_values[sym] = float(data.get("expected_value") or 0.0)

    t_docs = await db_module.db.collection("trades").get()
    trades = [Trade(id=d.id, **d.to_dict()) for d in t_docs]
    # Cost-basis accounting is order-dependent; make it deterministic
    trades.sort(key=lambda t: t.created_at or dt.datetime.min.replace(tzinfo=dt.timezone.utc))

    positions: Dict[str, Dict[str, dict]] = {}   # user_id -> symbol -> position
    trade_counts: Dict[str, int] = {}

    def _pos(uid: str, sym: str) -> dict:
        return positions.setdefault(uid, {}).setdefault(sym, {
            "qty": Decimal("0"),
            "total_cost": Decimal("0"),
            "realized_pnl": Decimal("0"),
        })

    for trade in trades:
        price = Decimal(trade.price)
        qty = Decimal(trade.qty)
        _pnl_apply_buy(_pos(trade.buyer_id, trade.symbol), price, qty)
        _pnl_apply_sell(_pos(trade.seller_id, trade.symbol), price, qty)
        trade_counts[trade.buyer_id] = trade_counts.get(trade.buyer_id, 0) + 1
        trade_counts[trade.seller_id] = trade_counts.get(trade.seller_id, 0) + 1

    pnls: Dict[str, float] = {}
    for uid, syms in positions.items():
        total_pnl = Decimal("0")
        for symbol, pos in syms.items():
            qty = pos["qty"]
            total_cost = pos["total_cost"]

            if symbol in game_expected_values:
                ref_price = Decimal(str(game_expected_values[symbol]))
            else:
                market_ref = get_ref_price(symbol)
                ref_price = Decimal(str(market_ref)) if market_ref else Decimal("0")

            unrealized = Decimal("0")
            if qty != 0 and ref_price > 0:
                avg_cost = total_cost / abs(qty)
                if qty > 0:
                    unrealized = (ref_price - avg_cost) * qty
                else:
                    unrealized = (avg_cost - ref_price) * abs(qty)

            total_pnl += pos["realized_pnl"] + unrealized
        pnls[uid] = float(total_pnl)

    return pnls, trade_counts


@router.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
        request: Request,
        user: User = Depends(require_admin)
):
    """Admin dashboard page"""
    # Get all users
    users_ref = db_module.db.collection("users")
    u_docs = await users_ref.get()
    users = [User(id=d.id, **d.to_dict()) for d in u_docs]

    # One pass over all trades: P&L + trade counts for every user
    pnls, trade_counts = await calculate_all_user_stats()

    # One projected query for order counts (only user_id is transferred)
    o_docs = await db_module.db.collection("orders").select(["user_id"]).get()
    order_counts: Dict[str, int] = {}
    for d in o_docs:
        ouid = d.get("user_id")
        if ouid:
            order_counts[ouid] = order_counts.get(ouid, 0) + 1

    total_trades = sum(trade_counts.values()) // 2  # each trade has a buyer and a seller

    user_stats = []
    for u in users:
        uid = str(u.id)
        user_stats.append({
            "id": uid,
            "username": u.username,
            "balance": u.balance,
            "pnl": pnls.get(uid, 0.0),
            "orders": order_counts.get(uid, 0),
            "trades": trade_counts.get(uid, 0),
            "is_admin": u.is_admin,
            "is_blacklisted": u.is_blacklisted,
            "role": mb.role_of(u.model_dump()),
            "membership": mb.membership_of(u.model_dump()),
            "created_at": u.created_at
        })

    # Sort by P&L for leaderboard
    leaderboard = sorted(user_stats, key=lambda x: x["pnl"], reverse=True)

    # Get all games across custom + built-in collections
    games = []

    # Custom games (filter on is_active)
    custom_q = db_module.db.collection("custom_games").where("is_active", "==", True)
    for d in await custom_q.get():
        data = d.to_dict()
        games.append({
            "id": d.id,
            "type": "custom",
            "type_label": GAME_TYPE_LABELS["custom"],
            "symbol": data.get("symbol", ""),
            "name": data.get("name", ""),
            "instructions": data.get("instructions", ""),
            "expected_value": data.get("expected_value"),
            "is_visible": data.get("is_visible", True),
            "is_paused": data.get("is_paused", False),
            "created_at": data.get("created_at"),
        })

    # Built-in games — filter out finished docs
    for gtype in ("fiveos", "headline", "poker_auction", "mental_math"):
        coll = db_module.db.collection(GAME_COLLECTIONS[gtype])
        for d in await coll.get():
            data = d.to_dict()
            if data.get("status") == "finished":
                continue
            join_code = data.get("join_code", "")
            label = GAME_TYPE_LABELS[gtype]
            games.append({
                "id": d.id,
                "type": gtype,
                "type_label": label,
                "symbol": join_code,
                "name": f"{label} · {join_code}" if join_code else label,
                "instructions": "-",
                "expected_value": None,
                "is_visible": data.get("is_visible", True),
                "is_paused": data.get("is_paused", False),
                "created_at": data.get("created_at"),
            })

    # Sort newest first; treat missing created_at as epoch.
    # Firestore timestamps are timezone-aware, so the fallback must be too,
    # otherwise mixing them in one sort raises TypeError.
    _epoch = dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    def _created_key(g):
        ts = g.get("created_at")
        if ts is None:
            return _epoch
        if ts.tzinfo is None:
            return ts.replace(tzinfo=dt.timezone.utc)
        return ts

    games.sort(key=_created_key, reverse=True)

    return templates.TemplateResponse("admin.html", {
        "request": request,
        "user": user,
        "users": user_stats,
        "leaderboard": leaderboard,
        "total_users": len(users),
        "total_trades": total_trades,
        "games": games,
        "roles": mb.ROLES,
    })


# Custom Game Management
class GameCreate(BaseModel):
    symbol: str
    name: str
    instructions: str
    expected_value: float
    game_type: str = "market"  # "market", "5os", "other"


class NewsCreate(BaseModel):
    content: str  # creat news


class NewsUpdate(BaseModel):
    content: str  # edit news


@router.post("/admin/games")
async def create_game(
        game: GameCreate,
        admin: User = Depends(require_admin)
):
    """Create a new custom game"""
    # Validate symbol format
    symbol = game.symbol.upper().strip()
    if not symbol.startswith("GAME"):
        raise HTTPException(status_code=400, detail="Symbol must start with 'GAME'")

    # Check if symbol already exists
    games_ref = db_module.db.collection("custom_games")
    q = games_ref.where("symbol", "==", symbol).limit(1)
    docs = await q.get()
    
    if docs:
        raise HTTPException(status_code=400, detail=f"Game with symbol {symbol} already exists")

    game_id = f"game_{symbol.lower()}"
    # Validate game_type
    valid_types = ("market", "5os", "other")
    gtype = game.game_type if game.game_type in valid_types else "other"

    new_game = CustomGame(
        id=game_id,
        symbol=symbol,
        name=game.name,
        instructions=game.instructions,
        expected_value=game.expected_value,
        game_type=gtype,
        is_active=True,
        created_by=str(admin.id),
        created_at=dt.datetime.utcnow(),
        updated_at=dt.datetime.utcnow()
    )

    await db_module.db.collection("custom_games").document(game_id).set(new_game.model_dump(exclude={"id"}))

    # Add to order books
    from app.state import books
    from app.order_book import OrderBook
    books[symbol] = OrderBook()

    return {"ok": True, "game": {
        "id": str(new_game.id),
        "symbol": new_game.symbol,
        "name": new_game.name,
        "instructions": new_game.instructions,
        "expected_value": new_game.expected_value
    }}


@router.put("/admin/games/{game_id}")
async def update_game(
        game_id: str,
        game: GameCreate,
        admin: User = Depends(require_admin)
):
    """Update a custom game"""
    # game_id is the document ID
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()
    
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")

    update_data = {
        "name": game.name,
        "instructions": game.instructions,
        "expected_value": game.expected_value,
        "updated_at": dt.datetime.utcnow()
    }

    await doc_ref.update(update_data)

    return {"ok": True, "message": "Game updated"}

@router.delete("/admin/games/{game_id}")
async def delete_game(
        game_id: str,
        admin: User = Depends(require_admin)
):
    """Deactivate a custom game"""
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()
    
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")

    await doc_ref.update({
        "is_active": False,
        "updated_at": dt.datetime.utcnow()
    })

    return {"ok": True, "message": "Game deactivated"}

@router.post("/admin/games/{game_id}/show")
async def show_game(
        game_id: str,
        admin: User = Depends(require_admin)
):
    """Mark a custom game as visible in the lobby and /symbols."""
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()

    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")

    await doc_ref.update({"is_visible": True})
    return {"ok": True, "id": game_id, "is_visible": True}


@router.post("/admin/games/{game_id}/hide")
async def hide_game(
        game_id: str,
        admin: User = Depends(require_admin)
):
    """Hide a custom game so users cannot see it in the lobby or /symbols."""
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()

    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")

    await doc_ref.update({"is_visible": False})
    return {"ok": True, "id": game_id, "is_visible": False}


@router.post("/admin/games/{game_id}/pause")
async def pause_game(
        game_id: str,
        admin: User = Depends(require_admin)
):
    """Pause trading for a custom game."""
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()

    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")

    await doc_ref.update({"is_paused": True})
    return {"ok": True, "id": game_id, "is_paused": True}


@router.post("/admin/games/{game_id}/resume")
async def resume_game(
        game_id: str,
        admin: User = Depends(require_admin)
):
    """Resume trading for a custom game."""
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()

    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")

    await doc_ref.update({"is_paused": False})
    return {"ok": True, "id": game_id, "is_paused": False}


class ResolveGame(BaseModel):
    expected_value: float


@router.post("/admin/games/{game_id}/resolve")
async def resolve_game(
        game_id: str,
        resolve_data: ResolveGame,
        admin: User = Depends(require_admin)
):
    """Update the expected value for a custom game (used for final P&L calculation)"""
    doc_ref = db_module.db.collection("custom_games").document(game_id)
    doc = await doc_ref.get()

    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")
        
    db_game_data = doc.to_dict()

    # Update the expected value
    old_value = db_game_data.get("expected_value", 0.0)
    
    await doc_ref.update({
        "expected_value": resolve_data.expected_value,
        "updated_at": dt.datetime.utcnow()
    })

    return {
        "ok": True,
        "message": f"Expected value updated from ${old_value:.2f} to ${resolve_data.expected_value:.2f}",
        "old_value": old_value,
        "new_value": resolve_data.expected_value
    }


# ---- Generic typed game admin endpoints (works for custom + built-in) ----

async def _get_game_doc(game_type: str, game_id: str):
    coll_name = _collection_for(game_type)
    doc_ref = db_module.db.collection(coll_name).document(game_id)
    doc = await doc_ref.get()
    if not doc.exists:
        raise HTTPException(status_code=404, detail="Game not found")
    return doc_ref


async def _update_game(game_type: str, game_id: str, changes: dict) -> None:
    """Live games are kept in memory (app/live.py): change them through their
    store so the copy there doesn't overwrite this. Others go straight to
    Firestore."""
    coll_name = _collection_for(game_type)
    store = live.store_for(coll_name)
    if store:
        async with store.edit(game_id) as game:
            game.update(changes)
        return
    doc_ref = await _get_game_doc(game_type, game_id)
    await doc_ref.update(changes)


@router.post("/admin/games/{game_type}/{game_id}/pause")
async def pause_game_typed(game_type: str, game_id: str, admin: User = Depends(require_admin)):
    await _update_game(game_type, game_id, {"is_paused": True})
    return {"ok": True, "id": game_id, "is_paused": True}


@router.post("/admin/games/{game_type}/{game_id}/resume")
async def resume_game_typed(game_type: str, game_id: str, admin: User = Depends(require_admin)):
    await _update_game(game_type, game_id, {"is_paused": False})
    return {"ok": True, "id": game_id, "is_paused": False}


@router.post("/admin/games/{game_type}/{game_id}/hide")
async def hide_game_typed(game_type: str, game_id: str, admin: User = Depends(require_admin)):
    await _update_game(game_type, game_id, {"is_visible": False})
    return {"ok": True, "id": game_id, "is_visible": False}


@router.post("/admin/games/{game_type}/{game_id}/show")
async def show_game_typed(game_type: str, game_id: str, admin: User = Depends(require_admin)):
    await _update_game(game_type, game_id, {"is_visible": True})
    return {"ok": True, "id": game_id, "is_visible": True}


@router.delete("/admin/games/{game_type}/{game_id}")
async def delete_game_typed(game_type: str, game_id: str, admin: User = Depends(require_admin)):
    if game_type == "custom":
        await _update_game(game_type, game_id, {"is_active": False, "updated_at": dt.datetime.utcnow()})
    else:
        # Built-in games use status lifecycle
        await _update_game(game_type, game_id, {"status": "finished"})
    return {"ok": True, "message": "Game deleted"}


@router.post("/admin/users/{user_id}/blacklist")
async def blacklist_user(
        user_id: str,
        admin: User = Depends(require_admin)
):
    """Blacklist a user"""
    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    
    if not doc.exists:
        raise HTTPException(status_code=404, detail="User not found")
    
    u_data = doc.to_dict()
    if u_data.get("is_admin"):
         raise HTTPException(status_code=400, detail="Cannot blacklist admin users")

    await doc_ref.update({"is_blacklisted": True})

    return {"ok": True, "message": f"User {u_data.get('username')} blacklisted"}


@router.post("/admin/users/{user_id}/unblacklist")
async def unblacklist_user(
        user_id: str,
        admin: User = Depends(require_admin)
):
    """Remove blacklist from a user"""
    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    
    if not doc.exists:
        raise HTTPException(status_code=404, detail="User not found")

    await doc_ref.update({"is_blacklisted": False})
    
    u_data = doc.to_dict()
    return {"ok": True, "message": f"User {u_data.get('username')} unblacklisted"}


@router.delete("/admin/users/{user_id}")
async def delete_user(
        user_id: str,
        admin: User = Depends(require_admin)
):
    """Delete a user and all their data"""
    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    
    if not doc.exists:
        raise HTTPException(status_code=404, detail="User not found")
        
    u_data = doc.to_dict()
    if u_data.get("is_admin"):
        raise HTTPException(status_code=400, detail="Cannot delete admin users")

    # Their programme application (if any) — otherwise a Fast-Track or
    # General Attendance registration outlives the account and keeps
    # counting against the outreach event's capacity forever.
    app_doc_ref = db_module.db.collection("applications").document(user_id)
    app_doc = await app_doc_ref.get()
    application_removed = app_doc.exists
    if app_doc.exists:
        app_data = app_doc.to_dict() or {}
        cv_blobs = {u_data.get("cv_blob_path"), app_data.get("cv_blob_path")} - {None}
        for blob_name in cv_blobs:
            if db_module.bucket:
                try:
                    await asyncio.to_thread(db_module.bucket.blob(blob_name).delete)
                except Exception as exc:
                    log.warning("delete_user: could not remove CV blob %s: %s", blob_name, exc)
        await app_doc_ref.delete()
    elif u_data.get("cv_blob_path") and db_module.bucket:
        try:
            await asyncio.to_thread(db_module.bucket.blob(u_data["cv_blob_path"]).delete)
        except Exception as exc:
            log.warning("delete_user: could not remove CV blob %s: %s", u_data["cv_blob_path"], exc)

    # Their event sign-ups — a confirmed place would otherwise keep counting
    # against an event's capacity after the account is gone.
    for d in await db_module.db.collection("event_signups").where("user_id", "==", user_id).get():
        await d.reference.delete()

    # Delete user's orders
    orders_ref = db_module.db.collection("orders")
    o_docs = await orders_ref.where("user_id", "==", user_id).get()
    for d in o_docs:
        await d.reference.delete()

    # Delete user's trades (simpler to query separately for buyer/seller or just iterate if not too many)
    # A cleaner way is complex OR query or two queries.
    trades_ref = db_module.db.collection("trades")
    t_docs_1 = await trades_ref.where("buyer_id", "==", user_id).get()
    t_docs_2 = await trades_ref.where("seller_id", "==", user_id).get()
    
    # Use a set of IDs to avoid double delete if user bought from themselves (unlikely but possible logic)
    t_ids = set()
    for d in t_docs_1 + t_docs_2:
        if d.id not in t_ids:
            await d.reference.delete()
            t_ids.add(d.id)

    # Ratings and XP live outside the user document, so deleting only the user
    # left them on the leaderboards as a ghost.
    leftovers = [
        ("player_scores", user_id),
        ("crash_ledger_profiles", user_id),
        ("interview_oa_sessions", user_id),     # their assessment answers
    ]
    for coll, doc_id in leftovers:
        try:
            await db_module.db.collection(coll).document(str(doc_id)).delete()
        except Exception as exc:
            log.warning("delete_user: could not remove %s/%s: %s", coll, doc_id, exc)
    # Sign-in links made for them (each holds their email) and copies of
    # their 5Os answers.
    for coll, field in (("login_links", "uid"), ("fiveos_submissions", "user_id")):
        try:
            for d in await db_module.db.collection(coll).where(field, "==", user_id).get():
                await d.reference.delete()
        except Exception as exc:
            log.warning("delete_user: could not clear %s for %s: %s", coll, user_id, exc)

    # Delete user
    await doc_ref.delete()

    # The account also exists in Firebase Auth, and that is what owns the email
    # address. Without this the record was gone from Firestore but signing up
    # again with the same email failed with "email already exists".
    auth_uid = u_data.get("firebase_uid") or user_id
    auth_removed = False
    auth_note = ""
    try:
        await asyncio.to_thread(fb_auth.delete_user, auth_uid)
        auth_removed = True
    except fb_auth.UserNotFoundError:
        # Accounts created through /auth/direct never had a Firebase record.
        auth_note = "no Firebase sign-in record to remove"
    except Exception as exc:
        log.error("delete_user: Firebase Auth delete failed for %s: %s", auth_uid, exc)
        auth_note = f"Firebase sign-in record could NOT be removed ({exc})"

    try:
        scores.invalidate_cache()
    except Exception:
        pass

    username = u_data.get("username")
    message = f"User {username} deleted"
    if application_removed:
        message += ", along with their programme application"
    if auth_removed:
        message += " — the email address is free to reuse"
    elif auth_note:
        message += f" — {auth_note}"

    return {
        "ok": True,
        "message": message,
        "auth_removed": auth_removed,
        "auth_note": auth_note,
        "application_removed": application_removed,
    }


@router.post("/admin/reset-all")
async def reset_all_users(
        admin: User = Depends(require_admin)
):
    """Reset all users to initial state"""
    # Reset all user balances except admins
    users_ref = db_module.db.collection("users")
    # Firestore doesn't support "not equal" easily combined with updates without iterating
    # We'll select all and filter in app, or use != query if index exists
    
    # Simple iteration for safety
    docs = await users_ref.get()
    batch = db_module.db.batch()
    
    for d in docs:
        u = d.to_dict()
        if not u.get("is_admin"):
             batch.update(d.reference, {"balance": 10000.0})
    
    await batch.commit()

    # Delete all trades
    # To delete all validly we must list and delete chunks
    async def delete_all_in_collection(coll_name, batch_size=50):
        coll_ref = db_module.db.collection(coll_name)
        while True:
            docs = await coll_ref.limit(batch_size).get()
            if not docs:
                break
            for d in docs:
                await d.reference.delete()

    await delete_all_in_collection("trades")
    from app import me as me_module
    me_module.trades_changed()
    await delete_all_in_collection("orders")

    # Clear in-memory order book, cached positions, and the trades tape
    from app.order_book import clear_all_orders
    clear_all_orders()
    from app import main as main_module
    main_module.positions.clear()
    from app import trade_tape
    trade_tape.clear_all()

    return {"ok": True, "message": "All users reset to initial state"}


@router.post("/admin/news")
async def admin_create_news(
        payload: NewsCreate,
        admin: User = Depends(require_admin)
):
    """Admin add news"""
    news_id = str(uuid.uuid4())
    item = MarketNews(
        id=news_id,
        content=payload.content,
        created_at=dt.datetime.utcnow()
    )
    
    await db_module.db.collection("market_news").document(news_id).set(item.model_dump(exclude={"id"}))
    
    return {
        "ok": True,
        "news": {
            "id": news_id,
            "content": item.content,
            "created_at": item.created_at.isoformat(),
        },
    }


@router.put("/admin/news/{news_id}")
async def admin_update_news(
        news_id: str,
        payload: NewsUpdate,
        admin: User = Depends(require_admin)
):
    """Admin edit existing news"""
    doc_ref = db_module.db.collection("market_news").document(news_id)
    doc = await doc_ref.get()
    
    if not doc.exists:
        raise HTTPException(status_code=404, detail="News not found")

    await doc_ref.update({
        "content": payload.content,
        # "updated_at": dt.datetime.utcnow() 
    })
    
    # Fetch updated if needed, or just return payload
    item_data = doc.to_dict()

    return {
        "ok": True,
        "news": {
            "id": news_id,
            "content": payload.content,
            "created_at": item_data.get("created_at").isoformat() if item_data.get("created_at") else "",
        },
    }


@router.delete("/admin/news/{news_id}")
async def admin_delete_news(
        news_id: str,
        admin: User = Depends(require_admin)
):
    """Admin delete news"""
    doc_ref = db_module.db.collection("market_news").document(news_id)
    doc = await doc_ref.get()

    if not doc.exists:
        raise HTTPException(status_code=404, detail="News not found")

    await doc_ref.delete()
    return {"ok": True}


# ── CV Book ───────────────────────────────────────────────────────────────────

class CvProfileUpdate(BaseModel):
    full_name: Optional[str] = None
    graduation_year: Optional[int] = None
    membership: Optional[str] = None


@router.put("/admin/users/{user_id}/cv-profile")
async def admin_update_cv_profile(
    user_id: str,
    payload: CvProfileUpdate,
    admin: User = Depends(require_admin),
):
    """Admin can set graduation year and membership for any user."""
    if payload.membership is not None and payload.membership not in mb.MEMBERSHIPS:
        raise HTTPException(400, "Invalid membership value")

    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    if not doc.exists:
        raise HTTPException(404, "User not found")

    update = {}
    if payload.full_name is not None:
        update["full_name"] = payload.full_name.strip()
    if payload.graduation_year is not None:
        update["graduation_year"] = payload.graduation_year
    if payload.membership is not None:
        update["membership"] = payload.membership
        update["track"] = {v: k for k, v in mb.LEGACY_TRACK_TO_MEMBERSHIP.items()}.get(
            payload.membership, "")

    if update:
        await doc_ref.update(update)
    return {"ok": True}


# ── Roles ─────────────────────────────────────────────────────────────────────

class RoleUpdate(BaseModel):
    role: str


@router.get("/admin/role-requests")
async def list_role_requests(admin: User = Depends(require_admin)):
    """Pending Recruiter/Host requests, oldest first."""
    docs = await db_module.db.collection("users").get()
    rows = []
    for d in docs:
        data = d.to_dict() or {}
        req = data.get("role_request") or {}
        if req.get("status") != "pending":
            continue
        rows.append({
            **mb.public_profile(d.id, data),
            "email": data.get("email") or "",
            "requested_role": req.get("role"),
            "firm": req.get("firm", ""),
            "note": req.get("note", ""),
            "created_at": req.get("created_at"),
        })
    rows.sort(key=lambda r: r.get("created_at") or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    return {"requests": rows, "roles": mb.ROLES}


@router.post("/admin/users/{user_id}/role-request/approve")
async def approve_role_request(user_id: str, admin: User = Depends(require_admin)):
    """Grant the requested role."""
    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    if not doc.exists:
        raise HTTPException(404, "User not found")

    req = (doc.to_dict() or {}).get("role_request") or {}
    role = req.get("role")
    if req.get("status") != "pending" or role not in mb.REQUESTABLE_ROLES:
        raise HTTPException(400, "No pending request for this user")

    await doc_ref.update({
        "role": role,
        "role_request": {**req, "status": "approved",
                         "decided_at": dt.datetime.utcnow(),
                         "decided_by": str(admin.id)},
    })
    return {"ok": True, "role": role}


@router.post("/admin/users/{user_id}/role-request/reject")
async def reject_role_request(user_id: str, admin: User = Depends(require_admin)):
    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    if not doc.exists:
        raise HTTPException(404, "User not found")

    req = (doc.to_dict() or {}).get("role_request") or {}
    if req.get("status") != "pending":
        raise HTTPException(400, "No pending request for this user")

    await doc_ref.update({"role_request": {**req, "status": "rejected",
                                           "decided_at": dt.datetime.utcnow(),
                                           "decided_by": str(admin.id)}})
    return {"ok": True}


@router.put("/admin/users/{user_id}/role")
async def set_user_role(user_id: str, payload: RoleUpdate, admin: User = Depends(require_admin)):
    """Set a role directly, without waiting for a request."""
    if payload.role not in mb.ROLE_KEYS:
        raise HTTPException(400, f"Unknown role. Choose from: {', '.join(sorted(mb.ROLE_KEYS))}")

    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    if not doc.exists:
        raise HTTPException(404, "User not found")

    await doc_ref.update({"role": payload.role})
    return {"ok": True, "role": payload.role}


@router.delete("/admin/users/{user_id}/cv")
async def admin_delete_cv(
    user_id: str,
    admin: User = Depends(require_admin),
):
    """Admin removes a member's uploaded CV."""
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")

    doc_ref = db_module.db.collection("users").document(user_id)
    doc = await doc_ref.get()
    if not doc.exists:
        raise HTTPException(404, "User not found")

    blob_name = (doc.to_dict() or {}).get("cv_blob_path")
    if blob_name:
        try:
            await asyncio.to_thread(db_module.bucket.blob(blob_name).delete)
        except Exception:
            pass
        await doc_ref.update({"cv_blob_path": None})
    return {"ok": True}


@router.get("/admin/cv-book/status")
async def cv_book_status(admin: User = Depends(require_admin)):
    """Return CV upload status for all non-admin users."""
    docs = await db_module.db.collection("users").get()
    result = []
    for d in docs:
        data = d.to_dict()
        if data.get("is_admin"):
            continue
        result.append({
            **mb.public_profile(d.id, data),
            "track": mb.membership_of(data),          # kept for the existing column
            "cv_uploaded": bool(data.get("cv_blob_path")),
            "cv_book_included": mb.cv_book_included(data),
            "opt_in_cv_book": data.get("opt_in_cv_book"),
            "opt_in_contact": mb.contactable(data),
        })
    result.sort(key=lambda x: (x["graduation_year"] or 9999, x["membership"], x["username"]))
    return result


@router.post("/admin/cv-book/generate")
async def generate_cv_book(
    year_label: str = "2025-2026",
    admin: User = Depends(require_admin),
):
    """Generate and stream the full CV book PDF."""
    from app.cv_book import build_cv_book
    import asyncio

    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")

    # Fetch all non-admin users
    docs = await db_module.db.collection("users").get()
    members = []
    for d in docs:
        data = d.to_dict()
        if data.get("is_admin") or data.get("is_blacklisted"):
            continue
        # Inclusion is now the member's own choice: analyst membership makes
        # them eligible, the CV-book opt-in decides.
        if not mb.cv_book_included(data):
            continue
        blob_path = data.get("cv_blob_path")
        cv_bytes = None
        if blob_path:
            try:
                blob = db_module.bucket.blob(blob_path)
                cv_bytes = await asyncio.to_thread(blob.download_as_bytes)
            except Exception:
                pass  # CV missing from storage; skip it
        members.append({
            "username": data.get("username", ""),
            "full_name": data.get("full_name") or data.get("username", ""),
            "graduation_year": data.get("graduation_year"),
            "track": mb.membership_of(data),
            "cv_bytes": cv_bytes,
        })

    # Run blocking PDF generation in a thread pool
    loop = asyncio.get_event_loop()
    pdf_bytes = await loop.run_in_executor(
        None, build_cv_book, members, year_label
    )

    filename = f"OAF_CV_Book_{year_label.replace('-', '_')}.pdf"
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

class TestInvite(BaseModel):
    to: str


@router.post("/admin/integrations/test-invite")
async def send_test_invite(req: TestInvite, admin: User = Depends(require_admin)):
    """Send one real test email with a working Meet link and calendar invite
    to an address the admin names (their own, to see what applicants get).

    The Meet event is kept, tomorrow at noon UK time, so the link can be
    tried; it's on the connected account's calendar and can be deleted there.
    Google's own invite isn't sent; the email is the invite, as for interviews.
    """
    to = (req.to or "").strip().lower()
    if "@" not in to or " " in to or len(to) > 254:
        raise HTTPException(400, "Enter an email address")
    london = dt.timezone(dt.timedelta(0))
    try:
        from zoneinfo import ZoneInfo
        london = ZoneInfo("Europe/London")
    except Exception:
        pass
    start = dt.datetime.combine(dt.datetime.now(london).date() + dt.timedelta(days=1), dt.time(12, 0), tzinfo=london)
    end = start + dt.timedelta(minutes=30)
    created = await gcal.create_meet_event(
        summary="AlphaBook test meeting",
        description="A test invite sent from the AlphaBook admin page. Safe to ignore or delete.",
        start=start, end=end, attendee_emails=[to],
    )
    if not created:
        raise HTTPException(502, "Google wouldn't create the Meet link. Run the connection check above for details.")
    when = f"{start.strftime('%A')} {start.day} {start.strftime('%B')}, 12:00 UK time"
    ics = mailer.build_ics_invite(
        uid=created.get("ical_uid") or created["event_id"], uid_domain=None if created.get("ical_uid") else "alphabook.uk",
        summary="AlphaBook test meeting",
        description=f"Google Meet: {created['meet_link']}",
        start=start, end=end, organizer_name="Alpha Fund",
        organizer_email=created.get("organizer_email") or gcal.ACCOUNT_EMAIL,
        attendee_name=to, attendee_email=to, location=created["meet_link"],
        sequence=int(created.get("sequence") or 0),
    )
    sent_from = await mailer.deliver(
        to, "AlphaBook test: email and Meet invite", "This is a test invite",
        (f"<p>This is a test from the AlphaBook admin page, to check that our emails and meeting "
         f"invites reach your inbox.</p>"
         f"<p><strong>When:</strong> {when} (30 minutes)<br>"
         f"<strong>Google Meet:</strong> <a href=\"{created['meet_link']}\">{created['meet_link']}</a></p>"
         f"<p>Nothing to do: you can ignore it, or open the link to check it works.</p>"),
        cta_label="Join Google Meet", cta_url=created["meet_link"], ics=ics,
    )
    if not sent_from:
        raise HTTPException(502, "The Meet link was made but the email didn't send. Check the server logs for 'mailer:'.")
    return {"ok": True, "sent_to": to, "sent_from": sent_from, "meet_link": created["meet_link"], "when": when}


@router.post("/admin/integrations/check")
async def check_integrations(admin: User = Depends(require_admin)):
    """Prove the Google connection and email actually work, end to end.

    Creates a throwaway Meet event on the connected calendar and deletes it
    straight away, then sends a short test email to that same account and
    reports which address it went out from. Nothing reaches applicants.
    """
    meet: Dict[str, object] = {"ok": False}
    if not gcal.CONFIGURED:
        meet["detail"] = "Not configured — GOOGLE_OAUTH_* env vars aren't set."
    else:
        start = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) + dt.timedelta(days=1)
        created = await gcal.create_meet_event(
            summary="AlphaBook connection check (safe to ignore)",
            description="Created and deleted automatically by the admin connection check.",
            start=start, end=start + dt.timedelta(minutes=30), attendee_emails=[],
        )
        if created:
            removed = await gcal.delete_event(created["event_id"])
            # Whose calendar the event really landed on — the account the
            # setup script was signed in as, which is also the account email
            # is sent through. Not necessarily GOOGLE_ACCOUNT_EMAIL.
            account = created.get("organizer_email") or gcal.ACCOUNT_EMAIL
            detail = (f"Created a Meet link on {account}'s calendar"
                      f"{' and removed the test event' if removed else ' (test event left behind — delete it by hand)'}.")
            if account.lower() != gcal.ACCOUNT_EMAIL.lower():
                detail += (f" The Google connection is signed in as {account}, not {gcal.ACCOUNT_EMAIL}: "
                           f"interviews go on {account}'s calendar, and email shows as sent on behalf of "
                           f"{account}. Re-run scripts/gcal_oauth_setup.py signed in as {gcal.ACCOUNT_EMAIL} "
                           f"and update GOOGLE_OAUTH_REFRESH_TOKEN.")
            meet = {"ok": True, "detail": detail, "account": account,
                    "sample_link": created["meet_link"]}
        else:
            meet["detail"] = ("Google refused — the saved sign-in may be wrong or revoked. "
                              "Check the server logs for the 'gcal:' error.")

    to = gcal.ACCOUNT_EMAIL
    sent_from = await mailer.deliver(
        to, "AlphaBook email check", "Email is working",
        "<p>This is a test sent from the AlphaBook admin page. Nothing to do.</p>",
    )
    if sent_from:
        detail = f"Sent a test email to {to} from {sent_from}."
        if sent_from != gcal.ACCOUNT_EMAIL:
            detail += (f" Emails are going out from {sent_from}, not {gcal.ACCOUNT_EMAIL}: "
                       "the main Google connection can't send email at the moment.")
        email = {"ok": True, "sent_from": sent_from, "detail": detail}
    else:
        email = {"ok": False, "detail": "The test email didn't send — check the server logs for 'mailer:'."}

    # The backup sender, on its own, so it's known to work before it's needed.
    if not gcal.BACKUP_CONFIGURED:
        backup = {"ok": False, "detail": "No backup sender connected (GOOGLE_BACKUP_REFRESH_TOKEN isn't set)."}
    else:
        backup_from = await mailer.deliver(
            to, "AlphaBook email check (backup sender)", "The backup sender is working",
            "<p>This is a test of the backup sender, from the AlphaBook admin page. Nothing to do.</p>",
            backup_only=True,
        )
        backup = ({"ok": True, "sent_from": backup_from,
                   "detail": f"Sent a test email to {to} from the backup sender, {backup_from}."}
                  if backup_from else
                  {"ok": False, "detail": f"The backup sender ({gcal.BACKUP_ACCOUNT_EMAIL}) couldn't send — "
                                          "check the server logs for 'mailer:'."})
    return {"meet": meet, "email": email, "backup_email": backup}
