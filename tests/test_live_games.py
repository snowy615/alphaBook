"""Every live game, end to end on the fake Firestore: polls cost nothing, and
people acting at the same moment never overwrite each other.

The guard at the bottom keeps it that way for games written later: a table's
/state endpoint must come from a LiveStore (see docs/LIVE_GAMES.md)."""

import asyncio
import inspect

import pytest

from app import db as db_module
from app.models import User
from tests.fakefs import FakeFirestore


def U(i: int) -> User:
    return User(id=f"u{i}", username=f"player{i}")


@pytest.fixture
def fs(monkeypatch):
    fake = FakeFirestore(latency=0.001)        # a real await per round trip, so requests interleave
    monkeypatch.setattr(db_module, "db", fake, raising=False)
    return fake


def run(coro):
    return asyncio.run(coro)


def quiet(fs):
    """Database round trips since the last call."""
    n = sum(fs.ops.values())
    fs.ops.clear()
    return n


class TestLoneBid:
    def test_a_table_plays_and_polls_cost_nothing(self, fs):
        from app import lone_bid as lb

        async def go():
            made = await lb.create_game(lb.SeatsRequest(seats=4), U(0))
            gid = made["game_id"]
            await asyncio.gather(*(lb.join_game(lb.JoinRequest(join_code=made["join_code"]), U(i)) for i in (1, 2, 3)))
            await lb.start_game(gid, lb.StartRequest(), U(0))
            quiet(fs)
            for _ in range(10):
                await asyncio.gather(*(lb.state(gid, U(i)) for i in range(4)))
            polls = quiet(fs)
            views = await asyncio.gather(*(lb.state(gid, U(i)) for i in range(4)))
            await asyncio.gather(*(lb.reveal(gid, lb.RevealRequest(cards=v["my"]["available"][:2]), U(i))
                                   for i, v in enumerate(views)))
            return polls, await lb.store.get(gid)
        polls, game = run(go())
        assert polls == 0
        assert len(game["players"]) == 4 and game["phase"] == "play"   # all four reveals landed


class TestToxicFlow:
    def test_joins_and_polls(self, fs):
        from app import toxic_flow as tf

        async def go():
            made = await tf.create_game(U(0))
            gid = made["game_id"]
            await asyncio.gather(*(tf.join_game(tf.JoinRequest(join_code=made["join_code"]), U(i)) for i in range(1, 6)))
            await tf.start_game(gid, U(0))
            quiet(fs)
            for _ in range(10):
                await asyncio.gather(*(tf.state(gid, U(i)) for i in range(6)))
            return quiet(fs), await tf.store.get(gid)
        polls, game = run(go())
        assert polls == 0 and len(game["players"]) == 6 and game["status"] == "playing"


class TestDarkPool:
    def test_joins_and_polls(self, fs):
        from app import dark_pool as dp

        async def go():
            made = await dp.create_game(U(0))
            gid = made["game_id"]
            await asyncio.gather(*(dp.join_game(dp.JoinRequest(join_code=made["join_code"]), U(i)) for i in range(1, 4)))
            await dp.start_game(gid, U(0))
            quiet(fs)
            for _ in range(10):
                await asyncio.gather(*(dp.state(gid, U(i)) for i in range(4)))
            return quiet(fs), await dp.store.get(gid)
        polls, game = run(go())
        assert polls == 0 and len(game["desks"]) == 4 and game["status"] == "playing"


class TestHeadline:
    def test_simultaneous_trades_all_count(self, fs):
        from app import headline as hl

        async def go():
            made = await hl.create_game(hl.CreateRequest(template=next(iter(hl.TEMPLATES))), U(0))
            gid = made["game_id"]
            await asyncio.gather(*(hl.join_game(hl.JoinRequest(join_code=made["join_code"]), U(i)) for i in range(1, 20)))
            await hl.start_game(gid, U(0))
            await asyncio.gather(*(hl.trade(gid, hl.TradeRequest(position=10 * i), U(i)) for i in range(1, 20)))
            quiet(fs)
            for _ in range(5):
                await asyncio.gather(*(hl.game_state(gid, U(i)) for i in range(20)))
            return quiet(fs), await hl.store.get(gid)
        polls, game = run(go())
        assert polls == 0
        assert len(game["players"]) == 20
        assert sum(1 for t in game["trades"].values() if t) == 19       # nobody's trade was overwritten


class TestPokerAuction:
    def test_simultaneous_joins_get_their_own_teams_and_bids_all_count(self, fs):
        from app import poker_auction as pa

        async def go():
            made = await pa.create_game(U(0))
            gid = made["game_id"]
            joined = await asyncio.gather(*(pa.join_game(pa.JoinRequest(join_code=made["join_code"]), U(i))
                                            for i in range(1, 9)))
            await pa.start_game(gid, U(0))
            await pa.advance(gid, U(0))                              # round 1 bidding
            await asyncio.gather(*(pa.submit_bid(gid, pa.BidRequest(amount=5 * i), U(i)) for i in range(1, 9)))
            quiet(fs)
            for _ in range(5):
                await asyncio.gather(*(pa.game_state(gid, U(i)) for i in range(1, 9)))
            return joined, quiet(fs), await pa.store.get(gid)
        joined, polls, game = run(go())
        assert len({j["team_id"] for j in joined}) == 8               # used to collide: team_{len+1}
        assert len(game["round_bids"]) == 8 and polls == 0


class TestFives:
    def test_answers_live_in_the_game_and_polls_dont_query(self, fs):
        from app import fiveos as fv

        async def go():
            made = await fv.create_game(U(0))
            gid = made["game_id"]
            await asyncio.gather(*(fv.join_game(fv.JoinRequest(join_code=made["join_code"]), U(i)) for i in range(1, 11)))
            await fv.advance_round(gid, U(0))
            await asyncio.gather(*(fv.submit_answers(gid, fv.SubmitRequest(est_q1=i, est_q2=-i, est_q3=90 + i), U(i))
                                   for i in range(1, 11)))
            quiet(fs)
            for _ in range(5):
                await asyncio.gather(*(fv.game_state(gid, U(i)) for i in range(1, 11)))
            polls = quiet(fs)
            for _ in range(4):                                      # rounds 2-5 with nobody answering, then finish
                await fv.advance_round(gid, U(0))
            await fv.advance_round(gid, U(0))
            first = await fv.game_state(gid, U(1))
            again = await fv.game_state(gid, U(1))
            return polls, await fv.store.get(gid), first, again
        polls, game, first, again = run(go())
        assert polls == 0
        assert len(game["submissions"]["1"]) == 10
        assert len(fs.peek_all("fiveos_submissions")) == 10           # the history copy is still kept
        assert game["status"] == "finished" and first["pnl"] == again["pnl"]   # worked out once


class TestMentalMath:
    def test_a_room_answering_at_once_loses_nothing(self, fs):
        from app import mental_math as mm

        async def go():
            made = await mm.create_game(mm.CreateGameRequest(question_types=["addition"], difficulty="easy",
                                                             num_questions=5, time_per_question=10), U(0))
            gid = made["game_id"]
            await asyncio.gather(*(mm.join_game(mm.JoinRequest(join_code=made["join_code"]), U(i)) for i in range(1, 31)))
            await mm.start_game(gid, U(0))
            for q in range(5):                                       # 30 people, each question at the same moment
                await asyncio.gather(*(mm.submit_answer(gid, mm.AnswerRequest(question_index=q, answer="1"), U(i))
                                       for i in range(1, 31)))
            quiet(fs)
            for _ in range(5):
                await asyncio.gather(*(mm.game_state(gid, U(i)) for i in range(1, 31)))
            return quiet(fs), await mm.store.get(gid)
        polls, game = run(go())
        assert polls == 0
        assert len(game["players"]) == 30                                # every join landed
        assert all(len(game["results"][f"u{i}"]["answers"]) == 5 for i in range(1, 31))


class TestInterviewOA:
    def test_polls_cost_nothing(self, fs, monkeypatch):
        from app import interview_oa as oa
        monkeypatch.setattr(oa, "PASSWORD", "letmein")

        async def go():
            await oa.unlock(oa.UnlockRequest(password="letmein"), U(1))
            await oa.start(U(1))
            quiet(fs)
            for _ in range(20):
                await oa.state(U(1))
            return quiet(fs), await oa.state(U(1))
        polls, view = run(go())
        assert polls == 0 and view["status"] == "active"


# ── The guard ────────────────────────────────────────────────────────────────

# /state endpoints that aren't a game table, and why they don't need a store.
NOT_GAME_TABLES = {
    "app.applications": "one applicant's own record, polled by that applicant alone",
    "app.learning_routes": "one person's study progress, not polled on a timer",
    "app.market_sim_py": "sim runs are kept in memory by the module itself",
    "app.crash_ledger": "rooms are kept in memory by the module itself",
}


def test_every_game_table_is_polled_from_a_live_store():
    from fastapi.routing import APIRoute

    from app import live
    from app.main import app

    checked = []
    for route in app.routes:
        if not isinstance(route, APIRoute) or "GET" not in route.methods or not route.path.endswith("/state"):
            continue
        module = inspect.getmodule(route.endpoint)
        if module.__name__ in NOT_GAME_TABLES:
            continue
        source = inspect.getsource(route.endpoint)
        assert isinstance(getattr(module, "store", None), live.LiveStore), (
            f"{module.__name__}: {route.path} is polled, so its tables must live in a live.LiveStore "
            f"named `store` (docs/LIVE_GAMES.md)")
        assert "db_module.db" not in source, f"{route.path} reads Firestore on every poll; use store.get"
        assert "current_user_for_polling" in source, f"{route.path}: use current_user_for_polling"
        checked.append(route.path)
    assert len(checked) >= 10
