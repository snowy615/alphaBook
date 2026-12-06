"""
5Os Card Game Router
====================
Endpoints for creating, joining, playing, and managing 5Os games.
"""
import logging
import random
import string
import statistics
from pathlib import Path
import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app import db as db_module
from app import live
from app import feedback as fb
from app import scores
from app.auth import current_user, current_user_for_polling
from app.models import User

log = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/5os", tags=["5os"])
BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _require_host(game_data: dict, user: User) -> None:
    """Whoever opened the room runs it; admins can step in."""
    if game_data.get("created_by") != str(user.id) and not user.is_admin:
        raise HTTPException(status_code=403, detail="Only the host of this room can do that")

# ---- Card helpers ----
SUITS = ["hearts", "diamonds", "clubs", "spades"]
RANKS = list(range(1, 14))  # 1=Ace .. 13=King
FULL_DECK = [{"suit": s, "rank": r} for s in SUITS for r in RANKS]

RANK_NAMES = {1: "A", 11: "J", 12: "Q", 13: "K"}
SUIT_SYMBOLS = {"hearts": "♥", "diamonds": "♦", "clubs": "♣", "spades": "♠"}


def card_label(card):
    rank = RANK_NAMES.get(card["rank"], str(card["rank"]))
    suit = SUIT_SYMBOLS.get(card["suit"], card["suit"])
    return f"{rank}{suit}"


def compute_actuals(deck_15):
    """Compute the 3 actual values from the 15 cards."""
    ranks_in = [c["rank"] for c in deck_15]
    ranks_present = set(ranks_in)

    # Q1: sum of ranks NOT in the 15 cards
    q1 = sum(r for r in RANKS if r not in ranks_present)

    # Q2: odd-rank sum minus even-rank sum
    odd_sum = sum(r for r in ranks_in if r % 2 == 1)
    even_sum = sum(r for r in ranks_in if r % 2 == 0)
    q2 = odd_sum - even_sum

    # Q3: sum of all 15 card ranks
    q3 = sum(ranks_in)

    return {"q1": q1, "q2": q2, "q3": q3}


def generate_join_code():
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=6))


# ---- Request schemas ----
class JoinRequest(BaseModel):
    join_code: str


class SubmitRequest(BaseModel):
    est_q1: float
    est_q2: float
    est_q3: float


class AssignTeamRequest(BaseModel):
    user_id: str
    team: str  # "A" or "B"


# ---- Pages ----
# Games live in app/live.py's store (memory first, one change at a time per
# game, Firestore written in the background). See docs/LIVE_GAMES.md.
store = live.LiveStore("fiveos_games", missing="Game not found")


@router.get("", include_in_schema=False)
async def rules_page(request: Request):
    """5Os rules and join page."""
    return templates.TemplateResponse("fiveos_rules.html", {
        "request": request,
        "app_name": "AlphaBook",
    })


@router.get("/game/{game_id}", include_in_schema=False)
async def game_page(game_id: str, request: Request):
    """5Os game page."""
    await store.get(game_id)
    return templates.TemplateResponse("fiveos_game.html", {
        "request": request,
        "app_name": "AlphaBook",
        "game_id": game_id,
    })


# ---- Admin: Create game ----
@router.post("/create")
async def create_game(user: User = Depends(current_user)):
    """Admin creates a new 5Os game."""
    # Build deck and select 15 cards
    deck = FULL_DECK.copy()
    random.shuffle(deck)
    deck_15 = deck[:15]

    # Pre-generate common cards for odd rounds (1, 3, 5)
    # These are cards from the 15 that are revealed to everyone
    common_indices = random.sample(range(15), 3)
    common_cards = {}
    for i, rnd in enumerate([1, 3, 5]):
        common_cards[str(rnd)] = deck_15[common_indices[i]]

    join_code = generate_join_code()

    game_data = {
        "join_code": join_code,
        "status": "lobby",
        "deck_15": deck_15,
        "common_cards": common_cards,
        "player_cards": {},
        "round_medians": {},
        "players": [],
        "submissions": {},   # {round: {user_id: {est_q1, est_q2, est_q3}}}
        "created_by": str(user.id),
        "created_at": dt.datetime.utcnow(),
    }
    game_id = await store.create(game_data)
    return {"ok": True, "game_id": game_id, "join_code": join_code}


# ---- Player: Join game ----
@router.post("/join")
async def join_game(req: JoinRequest, user: User = Depends(current_user)):
    """Player joins a 5Os game with a code."""
    code = req.join_code.strip().upper()
    game_id = await store.find("join_code", code, status="lobby") if code else None
    if not game_id:
        raise HTTPException(status_code=404, detail="Game not found or already started")

    async with store.edit(game_id) as game_data:
        if game_data.get("status") != "lobby" or not game_data.get("is_visible", True):
            raise HTTPException(status_code=404, detail="Game not found or already started")
        if game_data.get("is_paused", False):
            raise HTTPException(status_code=423, detail="Game is paused by admin")
        players = game_data.setdefault("players", [])
        if any(p["user_id"] == str(user.id) for p in players):
            return {"ok": True, "game_id": game_id, "message": "Already joined"}
        players.append({"user_id": str(user.id), "username": user.username, "team": ""})   # host assigns teams
    return {"ok": True, "game_id": game_id}


# ---- Admin: Assign team ----
@router.post("/game/{game_id}/team")
async def assign_team(game_id: str, req: AssignTeamRequest, user: User = Depends(current_user)):
    """Admin assigns a player to a team."""
    async with store.edit(game_id) as game_data:
        _require_host(game_data, user)
        for p in game_data.get("players", []):
            if p["user_id"] == req.user_id:
                p["team"] = req.team.upper()
                break
        else:
            raise HTTPException(status_code=404, detail="Player not in game")
    return {"ok": True}


# ---- Submissions ----
# Kept in the game itself ({round: {user_id: estimates}}) so a poll never has to
# query for them. Each one is also copied to fiveos_submissions, as before.
# Games from before that have none in the game: they're read from the
# collection once and kept.

def _subs(game_data: dict) -> dict:
    return game_data.get("submissions") or {}


async def _with_submissions(game_id: str, game_data: dict) -> dict:
    if "submissions" in game_data:
        return game_data
    docs = await db_module.db.collection("fiveos_submissions").where("game_id", "==", game_id).get()
    subs: dict = {}
    for d in docs:
        sub = d.to_dict() or {}
        subs.setdefault(str(sub.get("round")), {})[sub.get("user_id")] = {
            k: sub.get(k, 0) for k in ("est_q1", "est_q2", "est_q3")}
    async with store.edit(game_id) as game_data:
        game_data.setdefault("submissions", subs)
    return game_data


def _round_medians(game_data: dict, round_num: int) -> dict:
    """Median of each estimate submitted in a round."""
    rnd = list(_subs(game_data).get(str(round_num), {}).values())
    return {q: statistics.median([s.get(f"est_{q}", 0) for s in rnd]) if rnd else 0 for q in ("q1", "q2", "q3")}


# ---- Admin: Advance round ----
@router.post("/game/{game_id}/advance")
async def advance_round(game_id: str, user: User = Depends(current_user)):
    """Admin advances the game to the next round or finishes it."""
    await _with_submissions(game_id, await store.get(game_id))
    async with store.edit(game_id) as game_data:
        _require_host(game_data, user)
        status = game_data["status"]

        if status == "lobby":
            next_round = 1
        elif status.startswith("round_"):
            current_round = int(status.split("_")[1])
            # Medians for the round that's ending, before moving on
            game_data.setdefault("round_medians", {})[str(current_round)] = _round_medians(game_data, current_round)
            if current_round >= 5:
                game_data["status"] = "finished"
                await _record_scores(game_id, game_data)
                return {"ok": True, "status": "finished"}
            next_round = current_round + 1
        elif status == "finished":
            return {"ok": True, "status": "finished", "message": "Game already ended"}
        else:
            raise HTTPException(status_code=400, detail=f"Unknown status: {status}")

        # Deal each player a card for the new round, never one of the common cards
        deck_15 = game_data["deck_15"]
        common_set = {(cc["suit"], cc["rank"]) for cc in game_data.get("common_cards", {}).values()}
        pool = [c for c in deck_15 if (c["suit"], c["rank"]) not in common_set] or deck_15
        game_data.setdefault("player_cards", {})[str(next_round)] = {
            p["user_id"]: random.choice(pool) for p in game_data.get("players", [])}
        game_data["status"] = f"round_{next_round}"
    return {"ok": True, "status": f"round_{next_round}"}


# ---- Player: Submit answers ----
@router.post("/game/{game_id}/submit")
async def submit_answers(game_id: str, req: SubmitRequest, user: User = Depends(current_user)):
    """Player submits expected values and positions for current round."""
    uid = str(user.id)
    await _with_submissions(game_id, await store.get(game_id))
    async with store.edit(game_id) as game_data:
        if not game_data["status"].startswith("round_"):
            raise HTTPException(status_code=400, detail="Game is not in an active round")
        current_round = int(game_data["status"].split("_")[1])
        if uid not in [p["user_id"] for p in game_data.get("players", [])]:
            raise HTTPException(status_code=403, detail="You are not in this game")
        rnd = game_data.setdefault("submissions", {}).setdefault(str(current_round), {})
        if uid in rnd:
            raise HTTPException(status_code=400, detail="Already submitted for this round")
        rnd[uid] = {"est_q1": req.est_q1, "est_q2": req.est_q2, "est_q3": req.est_q3}

    # The history copy, outside the lock so a round's worth of answers aren't queued behind it.
    try:
        await db_module.db.collection("fiveos_submissions").document().set({
            "game_id": game_id, "round": current_round, "user_id": uid,
            "est_q1": req.est_q1, "est_q2": req.est_q2, "est_q3": req.est_q3})
    except Exception:
        log.warning("5Os: could not copy a submission for game %s to the history", game_id, exc_info=True)
    return {"ok": True}


# ---- Game state (polling) ----
@router.get("/game/{game_id}/state")
async def game_state(game_id: str, user: User = Depends(current_user_for_polling)):
    """Get current game state for a player. From memory: no lock, no database."""
    game_data = await store.get(game_id)
    uid = str(user.id)
    is_admin = user.is_admin
    players = game_data.get("players", [])
    if uid not in [p["user_id"] for p in players] and not is_admin:
        raise HTTPException(status_code=403, detail="Not in this game")
    game_data = await _with_submissions(game_id, game_data)        # once, for a game from before
    if game_data["status"] == "finished" and "pnl" not in game_data:
        async with store.edit(game_id) as game_data:               # once, for a game from before
            game_data.setdefault("pnl", _compute_pnl(game_data))
    status = game_data["status"]

    result = {
        "game_id": game_id,
        "status": status,
        "players": players,
        "join_code": game_data.get("join_code", ""),
        "is_admin": is_admin,
        # Host controls follow whoever opened the room, not staff status.
        "is_host": game_data.get("created_by") == uid or is_admin,
        "my_cards": {},       # cards shown to this player per round
        "common_cards": {},   # common cards per odd round
        "round_medians": game_data.get("round_medians", {}),
        "my_submissions": {rnd: dict(by_user[uid]) for rnd, by_user in _subs(game_data).items() if uid in by_user},
    }

    # Determine which rounds to show info for
    if status.startswith("round_"):
        current_round = int(status.split("_")[1])
    elif status == "finished":
        current_round = 5
    else:
        current_round = 0

    player_cards = game_data.get("player_cards", {})
    common_cards = game_data.get("common_cards", {})
    for rnd in range(1, current_round + 1):
        rnd_key = str(rnd)
        rnd_cards = player_cards.get(rnd_key, {})
        if uid in rnd_cards:
            result["my_cards"][rnd_key] = rnd_cards[uid]
        if rnd % 2 == 1 and rnd_key in common_cards:
            result["common_cards"][rnd_key] = common_cards[rnd_key]

    # Admin sees all player cards
    if is_admin:
        result["all_player_cards"] = player_cards

    # If game is finished, include actual values and PnL (worked out once, at the end)
    if status == "finished":
        result["actuals"] = compute_actuals(game_data["deck_15"])
        result["deck_15"] = game_data["deck_15"]
        result["pnl"] = game_data.get("pnl")
        result["optimal"] = _compute_optimal_estimates(game_data, uid)
        result["feedback"] = (game_data.get("feedback") or {}).get(uid)

    return result


def _compute_optimal_estimates(game_data: dict, user_id: str):
    """Compute optimal estimates per round based on cards known to the player."""
    player_cards = game_data.get("player_cards", {})
    common_cards = game_data.get("common_cards", {})

    optimal = {}
    known_cards = []  # accumulate known cards across rounds

    for rnd in range(1, 6):
        rnd_key = str(rnd)

        # Add this round's private card
        rnd_player_cards = player_cards.get(rnd_key, {})
        if user_id in rnd_player_cards:
            known_cards.append(rnd_player_cards[user_id])

        # Add common card for odd rounds
        if rnd % 2 == 1 and rnd_key in common_cards:
            known_cards.append(common_cards[rnd_key])

        # Deduplicate known cards (same card could appear twice)
        known_set = set()
        unique_known = []
        for c in known_cards:
            key = (c["suit"], c["rank"])
            if key not in known_set:
                known_set.add(key)
                unique_known.append(c)

        known_count = len(unique_known)
        unknown_count = 15 - known_count
        known_ranks = [c["rank"] for c in unique_known]
        known_rank_sum = sum(known_ranks)

        # Remaining pool: full deck minus known cards
        remaining_pool = [c for c in FULL_DECK if (c["suit"], c["rank"]) not in known_set]
        if remaining_pool:
            avg_remaining = sum(c["rank"] for c in remaining_pool) / len(remaining_pool)
        else:
            avg_remaining = 7  # fallback

        # Q3: sum of 15 cards = known_sum + unknown_count * avg_remaining
        opt_q3 = known_rank_sum + unknown_count * avg_remaining

        # Q2: odd-rank sum minus even-rank sum
        known_odd = sum(r for r in known_ranks if r % 2 == 1)
        known_even = sum(r for r in known_ranks if r % 2 == 0)
        remaining_odd = [c["rank"] for c in remaining_pool if c["rank"] % 2 == 1]
        remaining_even = [c["rank"] for c in remaining_pool if c["rank"] % 2 == 0]
        avg_odd = sum(remaining_odd) / len(remaining_odd) if remaining_odd else 0
        avg_even = sum(remaining_even) / len(remaining_even) if remaining_even else 0
        # Expected count of odd vs even among unknown cards
        total_remaining = len(remaining_pool)
        if total_remaining > 0:
            frac_odd = len(remaining_odd) / total_remaining
        else:
            frac_odd = 0.5
        exp_odd_count = unknown_count * frac_odd
        exp_even_count = unknown_count * (1 - frac_odd)
        opt_q2 = (known_odd + exp_odd_count * avg_odd) - (known_even + exp_even_count * avg_even)

        # Q1: sum of ranks NOT in the 15 cards
        # Expected: for each rank 1-13, probability it doesn't appear in 15
        known_ranks_set = set(known_ranks)
        # Ranks confirmed present → contribute 0 to Q1
        # Ranks not yet seen → may or may not appear in unknown cards
        opt_q1 = 0
        for rank in RANKS:
            if rank in known_ranks_set:
                continue  # This rank is in the 15, contributes 0
            # Probability none of the unknown cards have this rank
            cards_with_rank = sum(1 for c in remaining_pool if c["rank"] == rank)
            if total_remaining > 0 and unknown_count > 0:
                # Approximate prob this rank is absent from unknowns
                prob_absent_per_draw = 1 - cards_with_rank / total_remaining
                prob_absent_all = prob_absent_per_draw ** unknown_count
            else:
                prob_absent_all = 1
            opt_q1 += rank * prob_absent_all

        optimal[rnd_key] = {
            "q1": round(opt_q1, 2),
            "q2": round(opt_q2, 2),
            "q3": round(opt_q3, 2),
        }

    return optimal


async def _record_scores(game_id: str, game_data: dict) -> None:
    """Inside store.edit, as the game ends: work out the P&L once, rate each
    player, and write them a note on which estimate let them down."""
    game_data["pnl"] = pnl = _compute_pnl(game_data)
    try:
        actuals = compute_actuals(game_data["deck_15"])
        # Each player's own submissions, so the coaching can talk about which of
        # the three statistics they misread and in which direction.
        subs_by_user: dict = {}
        for rnd, by_user in _subs(game_data).items():
            for uid, sub in by_user.items():
                subs_by_user.setdefault(uid, []).append({"round": int(rnd), "user_id": uid, **sub})

        feedback_by_user = {}
        for uid, row in (pnl.get("players") or {}).items():
            coaching = fb.analyse("fiveos", {
                "rounds": subs_by_user.get(uid, []),
                "actuals": actuals,
                "pnl": row.get("pnl", 0.0),
            })
            feedback_by_user[uid] = coaching
            await scores.record_result(
                "fiveos", uid, row.get("username", ""), row.get("pnl", 0.0),
                game_id=game_id,
                detail={"team": row.get("team", "")},
                feedback=coaching,
            )
        await scores.rate_game("fiveos", game_id, [
            {"user_id": uid, "username": row.get("username", ""), "value": float(row.get("pnl", 0.0))}
            for uid, row in (pnl.get("players") or {}).items()
        ])
        game_data["feedback"] = feedback_by_user
    except Exception:
        log.warning("5Os score recording failed for game %s", game_id, exc_info=True)


def _compute_pnl(game_data: dict):
    """Compute PnL for all players with per-round breakdown."""
    actuals = compute_actuals(game_data["deck_15"])
    medians = game_data.get("round_medians", {})
    players = game_data.get("players", [])

    # Submissions by user: {user_id: {round: estimates}}
    user_subs: dict = {}
    for rnd, by_user in _subs(game_data).items():
        for uid, sub in by_user.items():
            user_subs.setdefault(uid, {})[rnd] = sub

    # Calculate PnL per player with per-round breakdown
    player_pnl = {}
    # Track cumulative team PnL per round for chart
    team_round_pnl = {}  # {team: [round1_cumulative, round2_cumulative, ...]}

    for p in players:
        uid = p["user_id"]
        total_pnl = 0
        round_pnls = []
        subs = user_subs.get(uid, {})

        for rnd in range(1, 6):
            rnd_key = str(rnd)
            sub = subs.get(rnd_key)
            rnd_medians = medians.get(rnd_key, {})
            rnd_pnl = 0

            if sub and rnd_medians:
                for qkey in ["q1", "q2", "q3"]:
                    med = rnd_medians.get(qkey, 0)
                    est = sub.get(f"est_{qkey}", 0)
                    actual = actuals[qkey]

                    # Position: est > median → long, est < median → short
                    # est == median → random 50/50
                    if est > med:
                        pnl = actual - med
                    elif est < med:
                        pnl = med - actual
                    else:
                        # 50/50 random
                        if random.random() < 0.5:
                            pnl = actual - med
                        else:
                            pnl = med - actual
                    fee = abs(est - med) / 3
                    rnd_pnl += pnl - fee

            total_pnl += rnd_pnl
            round_pnls.append(round(total_pnl, 2))  # cumulative

        player_pnl[uid] = {
            "user_id": uid,
            "username": p["username"],
            "team": p.get("team", ""),
            "pnl": round(total_pnl, 2),
            "round_pnls": round_pnls,
        }

        # Add to team cumulative
        team = p.get("team", "")
        if team:
            if team not in team_round_pnl:
                team_round_pnl[team] = [0, 0, 0, 0, 0]
            for i in range(5):
                team_round_pnl[team][i] += round_pnls[i] if i < len(round_pnls) else 0

    # Round team values
    for team in team_round_pnl:
        team_round_pnl[team] = [round(v, 2) for v in team_round_pnl[team]]

    # Total team PnL
    team_pnl = {}
    for uid, data in player_pnl.items():
        team = data["team"]
        if team:
            team_pnl[team] = team_pnl.get(team, 0) + data["pnl"]

    return {
        "players": player_pnl,
        "teams": team_pnl,
        "team_round_pnl": team_round_pnl,
        "winner": max(team_pnl, key=team_pnl.get) if team_pnl else None,
    }
