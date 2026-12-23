from __future__ import annotations
import asyncio, io, time, datetime as dt
from typing import Any, Dict, List, Optional
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from app import db as db_module
from google.cloud import firestore
from app.auth import check_password, current_user
from app.models import User, Trade as DBTrade, Order as DBOrder

# In-memory state helpers
from app.state import cancel_order_by_id

router = APIRouter(prefix="", tags=["me"])


def _now_ms() -> int:
    return int(time.time() * 1000)


@router.get("/me")
async def me(user: User = Depends(current_user)):
    """Simple identity endpoint used by the header/login UI."""
    name = getattr(user, "username", None) or getattr(user, "name", None) or getattr(user, "email", None)
    return {"id": str(user.id), "username": name or f"user-{user.id}"}



# ── A user's trades, briefly cached ───────────────────────────────────────────
# /me/summary and /me/pnl are polled every few seconds and both need the
# whole trade history. It's read once and reused until a trade is written
# (trades_changed, called wherever trades are saved) or TRADES_CACHE_SECONDS
# pass, so an open profile tab costs one query per change, not per poll.
TRADES_CACHE_SECONDS = 30.0
_trades_version = 0
_trades_cache: Dict[str, tuple] = {}


def trades_changed() -> None:
    global _trades_version
    _trades_version += 1


async def _my_trades(uid: str) -> List[DBTrade]:
    from google.cloud.firestore import FieldFilter, Or
    hit = _trades_cache.get(uid)
    if hit and hit[0] == _trades_version and time.monotonic() - hit[1] < TRADES_CACHE_SECONDS:
        return hit[2]
    version = _trades_version
    q = db_module.db.collection("trades").where(filter=Or(filters=[
        FieldFilter("buyer_id", "==", uid), FieldFilter("seller_id", "==", uid)])).order_by("created_at")
    trades = [DBTrade(id=d.id, **d.to_dict()) for d in await q.get()]
    if len(_trades_cache) > 2000:
        _trades_cache.clear()
    _trades_cache[uid] = (version, time.monotonic(), trades)
    return trades


@router.get("/me/summary")
async def me_summary(
        user: User = Depends(current_user)
):
    """Calculate positions and P&L from Trade table."""
    from app.market_data import get_ref_price

    # Fetch all trades for this user
    uid = str(user.id)
    
    trades = await _my_trades(uid)

    # Build positions from trades
    positions = {}

    for trade in trades:
        symbol = trade.symbol
        price = Decimal(trade.price)
        qty = Decimal(trade.qty)

        if symbol not in positions:
            positions[symbol] = {
                "qty": Decimal("0"),
                "total_cost": Decimal("0"),
                "realized_pnl": Decimal("0"),
            }

        pos = positions[symbol]

        # User is the buyer - going long
        if trade.buyer_id == uid:
            if pos["qty"] >= 0:
                # Opening or adding to long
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

        # User is the seller - going short
        if trade.seller_id == uid:
            if pos["qty"] <= 0:
                # Opening or adding to short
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

    # Calculate totals
    total_qty = Decimal("0")
    total_notional = Decimal("0")
    total_unrealized = Decimal("0")
    total_realized = Decimal("0")
    signed_cost = Decimal("0")     # +cost for longs (cash out), -proceeds for shorts (cash in)
    signed_value = Decimal("0")    # market value of longs minus liability of shorts

    for symbol, pos in positions.items():
        qty = pos["qty"]
        total_cost = pos["total_cost"]
        realized = pos["realized_pnl"]

        ref_price = get_ref_price(symbol) or 0.0
        ref_decimal = Decimal(str(ref_price))

        # Calculate average cost
        avg_cost = total_cost / abs(qty) if qty != 0 else Decimal("0")

        # Calculate unrealized P&L
        if qty > 0:
            unrealized = (ref_decimal - avg_cost) * qty
            signed_cost += total_cost
            signed_value += ref_decimal * qty
        elif qty < 0:
            unrealized = (avg_cost - ref_decimal) * abs(qty)
            signed_cost -= total_cost
            signed_value -= ref_decimal * abs(qty)
        else:
            unrealized = Decimal("0")

        notional = ref_decimal * abs(qty)

        total_qty += qty
        total_notional += notional
        total_unrealized += unrealized
        total_realized += realized

    avg_cost = (total_notional / abs(total_qty)) if total_qty != 0 else None
    starting_cash = 10000.0
    # Cash = starting cash + realized P&L - what was spent opening current positions
    # (short proceeds add to cash). Equity = cash + current value of positions.
    cash = starting_cash + float(total_realized) - float(signed_cost)
    equity = cash + float(signed_value)

    return {
        "positions": [],
        "totals": {
            "qty": float(total_qty),
            "notional": float(total_notional),
            "avg_cost": float(avg_cost) if avg_cost else None,
            "delta": float(total_qty),
            "pnl_open": float(total_unrealized),
            "pnl_day": float(total_unrealized),
            "cash": cash,
            "equity": equity,
        },
    }


@router.get("/me/pnl")
async def me_pnl(
        user: User = Depends(current_user)
):
    """Return a time series for the P&L chart."""
    
    pts: List[Dict[str, float]] = []
    uid = str(user.id)

    trades = await _my_trades(uid)

    # Track positions to calculate realized P&L over time
    positions: Dict[str, Dict[str, Decimal]] = {}
    cumulative_pnl = Decimal("0")

    for trade in trades:
        symbol = trade.symbol
        price = Decimal(trade.price)
        qty = Decimal(trade.qty)

        if symbol not in positions:
            positions[symbol] = {"qty": Decimal("0"), "total_cost": Decimal("0")}

        pos = positions[symbol]
        realized_this_trade = Decimal("0")

        if trade.buyer_id == uid:
            # User is buying
            if pos["qty"] < 0:
                # Covering short
                close_qty = min(qty, abs(pos["qty"]))
                avg_short = abs(pos["total_cost"] / pos["qty"])
                realized_this_trade = (avg_short - price) * close_qty

                remaining = qty - close_qty
                pos["qty"] += qty

                if pos["qty"] > 0:
                    pos["total_cost"] = price * remaining
                elif pos["qty"] == 0:
                    pos["total_cost"] = Decimal("0")
                else:
                    # Partial cover: remove the covered portion from cost basis
                    pos["total_cost"] -= avg_short * close_qty
            else:
                # Adding to long
                pos["total_cost"] += price * qty
                pos["qty"] += qty

        if trade.seller_id == uid:
            # User is selling
            if pos["qty"] > 0:
                # Closing long
                close_qty = min(qty, pos["qty"])
                avg_long = pos["total_cost"] / pos["qty"]
                realized_this_trade = (price - avg_long) * close_qty

                remaining = qty - close_qty
                pos["qty"] -= qty

                if pos["qty"] < 0:
                    pos["total_cost"] = price * remaining
                elif pos["qty"] == 0:
                    pos["total_cost"] = Decimal("0")
                else:
                    # Partial close: remove the sold portion from cost basis
                    pos["total_cost"] -= avg_long * close_qty
            else:
                # Adding to short
                pos["total_cost"] += price * qty
                pos["qty"] -= qty

        cumulative_pnl += realized_this_trade

        ts = trade.created_at
        if ts and hasattr(ts, "timestamp"):
            tms = int(ts.timestamp() * 1000)
        else:
            tms = _now_ms()

        pts.append({"t": tms, "y": float(cumulative_pnl)})

    return {"points": pts}


# ----------------------- OPEN ORDERS + CANCEL -----------------------

def _normalize_open_orders(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Make sure the shape is friendly to the frontend."""
    out: List[Dict[str, Any]] = []
    for r in rows or []:
        qty = float(r.get("qty") or r.get("quantity") or 0.0)
        filled = float(r.get("filled_qty") or r.get("filled") or r.get("executed_qty") or 0.0)
        out.append({
            "id": str(r.get("id") or r.get("order_id") or ""),
            "symbol": r.get("symbol") or r.get("sym") or "",
            "side": str(r.get("side") or "").upper(),
            "price": float(r.get("price") or r.get("px") or 0.0),
            "qty": qty,
            "filled_qty": filled,
            "remaining": max(qty - filled, 0.0),
            "status": r.get("status") or "OPEN",
            "created_at": r.get("created_at") or r.get("ts") or "",
        })
    out.sort(key=lambda v: v.get("created_at") or "", reverse=True)
    return out


@router.get("/me/orders", include_in_schema=False)
async def my_open_orders(
        user: User = Depends(current_user)
) -> List[Dict[str, Any]]:
    """List open orders from database."""
    orders_ref = db_module.db.collection("orders")
    q = orders_ref.where("user_id", "==", str(user.id)).where("status", "==", "OPEN").order_by("created_at", direction=firestore.Query.DESCENDING)
    docs = await q.get()

    orders = [DBOrder(id=d.id, **d.to_dict()) for d in docs]
    
    rows = []
    for o in orders:
        qty = Decimal(o.qty)
        filled = Decimal(o.filled_qty)
        rows.append({
            "id": o.order_id,
            "symbol": o.symbol,
            "side": o.side,
            "price": float(o.price),
            "qty": float(qty),
            "filled_qty": float(filled),
            "status": o.status,
            "created_at": o.created_at.isoformat(),
        })

    return _normalize_open_orders(rows)


async def _cancel_any(order_id: str, user) -> Dict[str, Any]:
    """Cancel order from both memory and database."""

    # First, check if order exists in database and belongs to user
    orders_ref = db_module.db.collection("orders")
    q = orders_ref.where("order_id", "==", order_id).where("user_id", "==", str(user.id)).where("status", "==", "OPEN").limit(1)
    docs = await q.get()

    if not docs:
        # Fallback: try memory only (if not in DB for some reason, though it should be)
         try:
            ok = cancel_order_by_id(order_id, str(user.id))
            if ok:
                return {"ok": True, "status": "CANCELED"}
         except Exception:
            pass
         raise HTTPException(status_code=404, detail="Order not found or already closed")

    db_order_doc = docs[0]

    # Cancelling is not allowed while the game is paused (same rule as DELETE /orders/{id})
    symbol = (db_order_doc.to_dict().get("symbol") or "").upper()
    if symbol:
        g_docs = await db_module.db.collection("custom_games").where("symbol", "==", symbol).limit(1).get()
        if g_docs and g_docs[0].to_dict().get("is_paused"):
            raise HTTPException(
                status_code=403,
                detail="Trading for this game is currently paused; orders cannot be cancelled."
            )

    # Try to cancel from in-memory book (may not exist if partially filled)
    try:
        cancel_order_by_id(order_id, str(user.id))
    except Exception:
        # Order might not be in memory anymore, that's ok
        pass

    # Always update database status
    await db_order_doc.reference.update({
        "status": "CANCELED",
        "updated_at": dt.datetime.utcnow()
    })

    return {"ok": True, "status": "CANCELED"}

@router.post("/me/orders/{order_id}/cancel", include_in_schema=False)
async def cancel_my_order_post(
        order_id: str,
        user: User = Depends(current_user)
):
    """Cancel order (POST)."""
    return await _cancel_any(order_id, user)


@router.delete("/orders/{order_id}", include_in_schema=False)
async def cancel_my_order_delete(
        order_id: str,
        user: User = Depends(current_user)
):
    """Cancel order (DELETE)."""
    return await _cancel_any(order_id, user)


# ── CV / Profile ──────────────────────────────────────────────────────────────

import os

from app import membership as mb

# No defaults — the repo is public. Unset means that tier can't be
# self-selected at all (see membership.validate_membership_change).
_ANALYST_PASSWORD = os.getenv("ANALYST_PASSWORD", "")
_BOOTCAMP_PASSWORD = os.getenv("BOOTCAMP_PASSWORD", "")


class ProfileUpdate(BaseModel):
    full_name: Optional[str] = None
    graduation_year: Optional[int] = None
    membership: Optional[str] = None
    club: Optional[str] = None
    # Required when moving to an analyst or bootcamp membership. Named
    # `analyst_password` for backwards compatibility with the old profile form.
    analyst_password: Optional[str] = None
    opt_in_contact: Optional[bool] = None
    opt_in_cv_book: Optional[bool] = None


class EmailPreference(BaseModel):
    address: str
    enabled: bool


class RoleRequest(BaseModel):
    role: str
    firm: Optional[str] = None
    note: Optional[str] = None


async def _email_addresses(uid: str, data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every address we email this person at, for Email preferences: their
    sign-in email, and the Oxford email on their application when that's a
    different address. Each is ticked unless they've unticked it."""
    found = [(data.get("email") or "", "Sign-in email")]
    app_doc = await db_module.db.collection("applications").document(uid).get()
    if app_doc.exists:
        found.insert(0, ((app_doc.to_dict() or {}).get("oxford_email") or "", "Oxford email on your application"))
    off = {(a or "").lower() for a in (data.get("email_opt_out") or [])}
    out: List[Dict[str, Any]] = []
    for address, label in found:
        address = address.strip()
        if address and address.lower() not in (o["address"].lower() for o in out):
            out.append({"address": address, "label": label, "enabled": address.lower() not in off})
    return out


@router.get("/me/profile")
async def get_my_profile(user: User = Depends(current_user)):
    """Identity, opt-ins and CV state for the signed-in user."""
    doc = await db_module.db.collection("users").document(str(user.id)).get()
    data = doc.to_dict() if doc.exists else {}
    req = data.get("role_request") or None
    return {
        **mb.public_profile(str(user.id), {**data, "username": user.username}),
        "email": data.get("email") or "",
        "cv_uploaded": bool(data.get("cv_blob_path")),
        "cv_book_included": mb.cv_book_included(data),
        "cv_book_eligible": mb.membership_of(data) in mb.CV_BOOK_ELIGIBLE,
        "opt_in_contact": mb.contactable(data),
        "opt_in_cv_book": data.get("opt_in_cv_book"),
        "role_request": ({"role": req.get("role"), "status": req.get("status"),
                          "firm": req.get("firm", "")} if req else None),
        "email_addresses": await _email_addresses(str(user.id), data),
        "vocabulary": mb.vocabulary(),
    }


@router.put("/me/email-preferences")
async def set_email_preference(payload: EmailPreference, user: User = Depends(current_user)):
    """Tick or untick one of your own addresses. Unticked addresses stop
    getting application and event emails (sign-in and verification emails
    still go to the sign-in email). At least one stays ticked, so there's
    always somewhere to tell you about your application."""
    uid = str(user.id)
    doc_ref = db_module.db.collection("users").document(uid)
    doc = await doc_ref.get()
    data = doc.to_dict() if doc.exists else {}
    addresses = await _email_addresses(uid, data)
    target = payload.address.strip().lower()
    if target not in (a["address"].lower() for a in addresses):
        raise HTTPException(400, "That isn't one of your email addresses")
    off = {(a or "").lower() for a in (data.get("email_opt_out") or [])}
    if payload.enabled:
        off.discard(target)
    else:
        off.add(target)
    if all(a["address"].lower() in off for a in addresses):
        raise HTTPException(400, "Keep at least one address ticked, so we can reach you about your application")
    await doc_ref.update({"email_opt_out": sorted(off)})
    return {"ok": True, "email_addresses": await _email_addresses(uid, {**data, "email_opt_out": sorted(off)})}


@router.put("/me/profile")
async def update_my_profile(
    payload: ProfileUpdate,
    user: User = Depends(current_user),
):
    """
    Update name, graduation year, membership, club and the two opt-ins.

    Analyst and bootcamp memberships stay password-gated. Role is deliberately
    absent: it is granted by an admin, never self-selected.
    """
    doc_ref = db_module.db.collection("users").document(str(user.id))
    update: Dict[str, Any] = {}

    if payload.membership is not None:
        # The Analyst and Bootcamp passwords are short: wrong guesses are
        # throttled (per person and overall) before they're even compared.
        gated = (_ANALYST_PASSWORD if payload.membership in mb.ANALYST_MEMBERSHIPS
                 else _BOOTCAMP_PASSWORD if payload.membership in mb.BOOTCAMP_MEMBERSHIPS else None)
        if gated is not None and not await check_password("membership", str(user.id),
                                                           payload.analyst_password, gated):
            raise HTTPException(403, "Incorrect password for "
                                + ("analyst" if payload.membership in mb.ANALYST_MEMBERSHIPS else "bootcamp")
                                + " membership")
        err = mb.validate_membership_change(
            payload.membership, payload.analyst_password,
            _ANALYST_PASSWORD, _BOOTCAMP_PASSWORD,
        )
        if err:
            raise HTTPException(403 if "password" in err else 400, err)
        update["membership"] = payload.membership
        # Keep the legacy field in step so anything still reading it agrees.
        update["track"] = {v: k for k, v in mb.LEGACY_TRACK_TO_MEMBERSHIP.items()}.get(
            payload.membership, "")

    if payload.club is not None:
        if payload.club not in mb.CLUBS:
            raise HTTPException(400, f"Unknown club. Choose from: {', '.join(mb.CLUBS)}")
        update["club"] = payload.club

    if payload.full_name is not None:
        update["full_name"] = payload.full_name.strip()
    if payload.graduation_year is not None:
        update["graduation_year"] = payload.graduation_year
    if payload.opt_in_contact is not None:
        update["opt_in_contact"] = bool(payload.opt_in_contact)
    if payload.opt_in_cv_book is not None:
        update["opt_in_cv_book"] = bool(payload.opt_in_cv_book)

    if update:
        await doc_ref.update(update)
    return {"ok": True}


@router.post("/me/role-request")
async def request_role(payload: RoleRequest, user: User = Depends(current_user)):
    """
    Ask for the Recruiter or Host role. An admin approves or rejects it.

    Nothing is granted here — a recruiter can see other students' performance
    and contact details, so the grant has to be a human decision.
    """
    if payload.role not in mb.REQUESTABLE_ROLES:
        raise HTTPException(400, f"You can request: {', '.join(sorted(mb.REQUESTABLE_ROLES))}")

    doc_ref = db_module.db.collection("users").document(str(user.id))
    doc = await doc_ref.get()
    data = doc.to_dict() if doc.exists else {}
    if mb.role_of(data) == payload.role:
        raise HTTPException(400, f"You already have the {payload.role} role")

    existing = data.get("role_request") or {}
    if existing.get("status") == "pending":
        raise HTTPException(400, "You already have a request waiting for review")

    await doc_ref.update({"role_request": {
        "role": payload.role,
        "firm": (payload.firm or "").strip()[:120],
        "note": (payload.note or "").strip()[:500],
        "status": "pending",
        "created_at": dt.datetime.utcnow(),
    }})
    return {"ok": True, "status": "pending"}


@router.delete("/me/role-request")
async def withdraw_role_request(user: User = Depends(current_user)):
    await db_module.db.collection("users").document(str(user.id)).update({"role_request": None})
    return {"ok": True}


@router.get("/me/cv")
async def view_my_cv(user: User = Depends(current_user)):
    """Stream the member's uploaded CV PDF for inline viewing."""
    bucket = db_module.bucket
    if not bucket:
        raise HTTPException(500, "Storage not configured")

    doc = await db_module.db.collection("users").document(str(user.id)).get()
    data = doc.to_dict() if doc.exists else {}
    blob_name = data.get("cv_blob_path")

    if not blob_name:
        raise HTTPException(404, "No CV uploaded yet")

    import asyncio
    pdf_bytes = await asyncio.get_event_loop().run_in_executor(
        None, bucket.blob(blob_name).download_as_bytes
    )
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "inline; filename=\"cv.pdf\""},
    )


@router.post("/me/cv")
async def upload_my_cv(
    file: UploadFile = File(...),
    user: User = Depends(current_user),
):
    """Upload or replace this member's CV PDF, stored under cvs/{year}/{track}/."""
    bucket = db_module.bucket
    if not bucket:
        raise HTTPException(500, "Storage not configured")

    filename = file.filename or ""
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(400, "Only PDF files are accepted")

    content = await file.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:  # 10 MB cap
        raise HTTPException(400, "File too large (max 10 MB)")
    if not content.startswith(b"%PDF-"):   # a renamed file isn't a PDF, whatever it's called
        raise HTTPException(400, "Only PDF files are accepted")

    # Fetch current profile to build the storage path by year/track
    doc = await db_module.db.collection("users").document(str(user.id)).get()
    profile = doc.to_dict() if doc.exists else {}

    grad_year = str(profile.get("graduation_year") or "unassigned")
    track_raw = profile.get("track") or ""
    # Sanitise track for use as a path segment
    track_folder = track_raw.replace(" ", "_") if track_raw else "General"

    # The new CV is saved first and the old one removed only after, so a
    # failed upload never leaves someone with no CV. Storage calls run off
    # the event loop: a 10 MB upload mustn't stall every other request.
    old_blob_name = profile.get("cv_blob_path")
    blob_name = f"cvs/{grad_year}/{track_folder}/{user.id}.pdf"
    blob = bucket.blob(blob_name)
    await asyncio.to_thread(blob.upload_from_string, content, content_type="application/pdf")

    await db_module.db.collection("users").document(str(user.id)).update({
        "cv_blob_path": blob_name,
    })
    if old_blob_name and old_blob_name != blob_name:
        try:
            await asyncio.to_thread(bucket.blob(old_blob_name).delete)
        except Exception:
            pass
    return {"ok": True, "blob_path": blob_name}


@router.delete("/me/cv")
async def delete_my_cv(user: User = Depends(current_user)):
    """Remove this member's uploaded CV."""
    bucket = db_module.bucket
    if not bucket:
        raise HTTPException(500, "Storage not configured")

    doc = await db_module.db.collection("users").document(str(user.id)).get()
    data = doc.to_dict() if doc.exists else {}
    blob_name = data.get("cv_blob_path")

    if blob_name:
        try:
            await asyncio.to_thread(bucket.blob(blob_name).delete)
        except Exception:
            pass
        await db_module.db.collection("users").document(str(user.id)).update({
            "cv_blob_path": None,
        })
    return {"ok": True}