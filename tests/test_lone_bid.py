"""Tests for app.lone_bid — lowest unique number wins.

Pinned: who wins a round (duplicates cancel, lowest single wins), what a
round costs (played card gone, the other locked for exactly one round),
rounds of eight turns that end when every card is played (the last turns
play themselves), two rounds for every table size, the ranking by points
(ties share a place, nobody eliminated), the clock, and that nobody sees another player's
pick before the phase closes.
"""

import datetime as dt
import random

import pytest

from app import feedback
from app import lone_bid as lb


class FakeUser:
    def __init__(self, uid, name="p", admin=False):
        self.id = uid
        self.username = name
        self.is_admin = admin


def make_game(humans=7):
    """``humans`` players (u0, u1, ...) filling every seat, in the reveal phase of round 1."""
    game = {"players": [lb.new_player(f"u{i}", f"p{i}") for i in range(humans)], "status": "lobby",
            "created_by": "u0", "join_code": "AAA111", "seats": humans}
    lb.start(game, "normal", random.Random(0))
    return game


def reveal_all(game, pairs):
    for uid, pair in pairs.items():
        lb.submit_reveal(game, uid, pair)


def play_all(game, cards):
    for uid, card in cards.items():
        lb.submit_play(game, uid, card)


def run_round(game, pairs, cards, rng=None):
    """One full round with everyone's choices given, ending in the result phase."""
    rng = rng or random.Random(1)
    reveal_all(game, pairs)
    assert lb.advance(game, rng=rng) and game["phase"] == "play"
    play_all(game, cards)
    assert lb.advance(game, rng=rng) and game["phase"] == "result"


def next_round(game):
    lb.advance(game, now=lb._now() + dt.timedelta(seconds=60), rng=random.Random(2))


def ids(game):
    return [p["user_id"] for p in lb.active(game)]


class TestWinner:
    def test_duplicates_cancel_and_the_lowest_single_wins(self):
        assert lb.winning_card([1, 1, 2, 3, 3]) == 2
        assert lb.winning_card([1, 1, 2, 2, 5, 7]) == 5
        assert lb.winning_card([4, 4, 6, 6]) is None
        assert lb.winning_card([8]) == 8

    def test_win_chances_are_exact(self):
        # One rival who plays 1 or 2 evenly: my 1 wins when they play 2; my 2
        # never wins (their 1 stands alone, or their 2 cancels mine).
        chance = lb.win_chances([[(1, 0.5), (2, 0.5)]])
        assert chance[1] == pytest.approx(0.5) and chance[2] == pytest.approx(0.0) and chance[3] == 0
        # Two rivals who both play 1: they cancel, so my 2 always wins.
        both = lb.win_chances([[(1, 1.0)], [(1, 1.0)]])
        assert both[2] == pytest.approx(1.0) and both[1] == 0


class TestRound:
    def test_winner_scores_face_value_and_cards_move(self):
        g = make_game()
        pairs = {"u0": [1, 2], "u1": [1, 3], "u2": [2, 4], "u3": [3, 5], "u4": [4, 6], "u5": [5, 7], "u6": [6, 8]}
        cards = {"u0": 1, "u1": 1, "u2": 2, "u3": 3, "u4": 4, "u5": 5, "u6": 6}
        run_round(g, pairs, cards)
        u2 = lb.player(g, "u2")
        assert g["last"]["winner"] == "u2" and g["last"]["value"] == 2 and g["last"]["cancelled"] == [1]
        assert u2["score"] == 2 and u2["turns_won"] == 1
        assert 2 not in u2["hand"] and u2["locked"] == 4              # played gone, the other locked
        assert lb.player(g, "u0")["cancelled"] == 1

    def test_a_locked_card_is_out_for_exactly_one_turn(self):
        g = make_game()
        others = lambda game: {uid: lb.available(lb.player(game, uid))[:2] for uid in ids(game) if uid != "u0"}
        pairs = {"u0": [3, 7], **others(g)}
        run_round(g, pairs, {uid: pr[0] for uid, pr in pairs.items()})
        next_round(g)
        assert lb.player(g, "u0")["locked"] == 7 and 7 not in lb.available(lb.player(g, "u0"))
        with pytest.raises(ValueError):
            lb.submit_reveal(g, "u0", [7, 1])
        pairs = {"u0": [1, 2], **others(g)}
        run_round(g, pairs, {uid: pr[0] for uid, pr in pairs.items()})
        next_round(g)
        u0 = lb.player(g, "u0")
        assert u0["locked"] == 2 and 7 in lb.available(u0)            # free again a round later
        assert 3 not in u0["hand"] and 1 not in u0["hand"]

    def test_reveal_and_play_are_checked(self):
        g = make_game()
        with pytest.raises(ValueError):
            lb.submit_reveal(g, "u0", [3, 3])                          # two different cards
        with pytest.raises(ValueError):
            lb.submit_reveal(g, "u0", [3, 9])                          # not a card
        lb.submit_reveal(g, "u0", [3, 4])
        with pytest.raises(ValueError):
            lb.submit_reveal(g, "u0", [5, 6])                          # once a round
        with pytest.raises(ValueError):
            lb.submit_play(g, "u0", 3)                                 # not time yet
        reveal_all(g, {f"u{i}": [1, 2] for i in range(1, 7)})
        lb.advance(g, rng=random.Random(0))
        with pytest.raises(ValueError):
            lb.submit_play(g, "u0", 5)                                 # only one you revealed
        lb.submit_play(g, "u0", 4)

    def test_nobody_sees_another_pick_before_the_phase_closes(self):
        g = make_game()
        lb.submit_reveal(g, "u0", [1, 8])
        seen = lb.state_view(g, "g", FakeUser("u1"))
        theirs = next(p for p in seen["players"] if p["user_id"] == "u0")
        assert "revealed" not in theirs and theirs["ready"] is True
        mine = lb.state_view(g, "g", FakeUser("u0"))
        assert next(p for p in mine["players"] if p["is_me"])["revealed"] == [1, 8]
        reveal_all(g, {f"u{i}": [2, 3] for i in range(1, 7)})
        lb.advance(g, rng=random.Random(0))
        lb.submit_play(g, "u0", 8)
        seen = lb.state_view(g, "g", FakeUser("u1"))
        theirs = next(p for p in seen["players"] if p["user_id"] == "u0")
        assert theirs["revealed"] == [1, 8] and "played" not in theirs   # pairs public, the play isn't

    def test_the_clock_picks_for_anyone_who_didnt(self):
        g = make_game()
        lb.submit_reveal(g, "u0", [1, 2])
        assert not lb.advance(g, rng=random.Random(0))                 # others still choosing
        later = lb._now() + dt.timedelta(seconds=lb.REVEAL_SECONDS + 1)
        lb.advance(g, now=later, rng=random.Random(0))
        assert g["phase"] == "play" and len(g["reveals"]) == 7
        lb.advance(g, now=later + dt.timedelta(seconds=lb.PLAY_SECONDS + 1), rng=random.Random(0))
        assert g["phase"] == "result" and g["history"][0]["round"] == 1


class TestRanking:
    def test_equal_points_share_a_place(self):
        g = make_game(4)
        for uid, pts in {"u0": 5, "u1": 7, "u2": 5, "u3": 0}.items():
            lb.player(g, uid)["score"] = pts
        assert [(place, p["user_id"]) for place, p in lb.ranking(g)][:1] == [(1, "u1")]
        assert [place for place, _ in lb.ranking(g)] == [1, 2, 2, 4]

    def test_the_last_round_ends_the_game_with_a_ranking(self):
        g = make_game(4)
        g["round"], g["turn"] = 2, 8
        lb.player(g, "u2")["score"] = 4
        run_round(g, {"u0": [1, 2], "u1": [1, 3], "u2": [5, 6], "u3": [7, 8]},
                  {"u0": 1, "u1": 1, "u2": 5, "u3": 7})                  # 1s cancel, u2's 5 wins
        assert [f["user_id"] for f in g["last"]["final"]][:1] == ["u2"] and g["last"]["final"][0]["score"] == 9
        next_round(g)
        assert g["status"] == "finished"
        assert all(p["status"] == "active" for p in lb.players(g))     # nobody eliminated
        table = lb.final_table(g)
        assert table[0]["user_id"] == "u2" and table[0]["place"] == 1 and table[0]["points"] == 9
        assert [r["place"] for r in table] == [1, 2, 2, 2]             # three on zero share 2nd


class TestFullGame:
    def test_three_rounds_then_a_ranking_by_points(self):
        rng = random.Random(5)
        g = {"players": [lb.new_player("h", "Hana")], "status": "lobby"}
        lb.start(g, "good", rng)
        assert len(lb.players(g)) == 7 and sum(p["is_bot"] for p in lb.players(g)) == 6
        now = lb._now()
        while g["status"] == "playing":
            now += dt.timedelta(seconds=60)
            lb.advance(g, now, rng)
        assert len(g["history"]) == 16
        table = lb.final_table(g)
        assert [r["points"] for r in table] == sorted((r["points"] for r in table), reverse=True)
        assert sum(r["points"] for r in table) == sum(h["value"] or 0 for h in g["history"])
        view = lb.state_view(g, "g", FakeUser("h"))
        assert view["status"] == "finished" and len(view["results"]) == 7

    def test_every_bot_level_plays_legally(self):
        for level in lb.BOT_LEVELS:
            rng = random.Random(3)
            g = {"players": [], "status": "lobby"}
            lb.start(g, level, rng)
            now = lb._now()
            while g["status"] == "playing":
                now += dt.timedelta(seconds=60)
                lb.advance(g, now, rng)
            assert g["status"] == "finished" and len(g["history"]) == 16

    def test_a_table_of_bots_plays_straight_through(self):
        rng = random.Random(4)
        g = {"players": [], "status": "lobby"}
        lb.start(g, "noob", rng)
        lb.advance(g, lb._now(), rng)
        assert g["status"] == "finished" and len(g["history"]) == 16


class TestRounds:
    def test_a_round_uses_every_card_then_hands_come_back(self):
        g = make_game(3)
        rng, now, seen = random.Random(7), lb._now(), []
        while g["round"] == 1:
            if g["phase"] == "reveal":
                for uid in ids(g):
                    if uid not in g["reveals"]:
                        lb.submit_reveal(g, uid, lb.available(lb.player(g, uid))[:2])
            elif g["phase"] == "play":
                for uid in ids(g):
                    if uid not in g["plays"]:
                        lb.submit_play(g, uid, g["reveals"][uid][0])
            else:
                seen.append(g["turn"])
                now += dt.timedelta(seconds=60)
            lb.advance(g, now=now, rng=rng)
        assert sorted(set(seen)) == list(range(1, 9))
        assert all(lb.player(g, uid)["turns_played"] == 8 for uid in ids(g))
        assert (g["round"], g["turn"]) == (2, 1)
        assert all(p["hand"] == list(lb.CARDS) and p["locked"] is None for p in lb.active(g))

    def test_the_last_turns_of_a_round_play_themselves(self):
        g = make_game(3)
        for p in lb.active(g):
            p["hand"], p["locked"] = [2, 6], 6                          # turn 7: only the 2 may be shown
        g["turn"] = 7
        lb._open(g, "reveal", lb.REVEAL_SECONDS, random.Random(0))
        assert all(g["reveals"][uid] == [2] for uid in ids(g))
        lb.advance(g, rng=random.Random(0))                            # straight through: no choice to make
        assert g["phase"] == "result" and g["last"]["cancelled"] == [2]
        next_round(g)                                                  # turn 8 plays itself too
        assert (g["turn"], g["phase"]) == (8, "result") and all(p["hand"] == [] for p in lb.active(g))
        assert g["last"]["plays"] == {uid: 6 for uid in ids(g)}

    def test_two_cards_left_to_show_are_shown_but_you_still_choose_the_play(self):
        g = make_game(3)
        for p in lb.active(g):
            p["hand"], p["locked"] = [1, 4, 7], 7
        lb._open(g, "reveal", lb.REVEAL_SECONDS, random.Random(0))
        assert all(g["reveals"][uid] == [1, 4] for uid in ids(g))
        lb.advance(g, rng=random.Random(0))
        assert g["phase"] == "play" and not g["plays"]


class TestSkip:
    def test_the_host_can_end_a_result_early_but_only_that_one(self):
        g = make_game(3)
        run_round(g, {uid: [1, 2] for uid in ids(g)}, {uid: 1 for uid in ids(g)})
        assert g["phase"] == "result"
        assert not lb.skip_result(g, 1, 2)                              # not the result on screen
        assert lb.skip_result(g, 1, 1)
        lb.advance(g, rng=random.Random(0))
        assert (g["turn"], g["phase"]) == (2, "reveal")
        assert not lb.skip_result(g, 1, 1)                              # a second click does nothing

    def test_the_result_lasts_fifteen_seconds(self):
        g = make_game(3)
        run_round(g, {uid: [1, 2] for uid in ids(g)}, {uid: 1 for uid in ids(g)})
        assert lb._seconds_left(g) in (14, 15) and lb._phase_total(g) == 15


class TestTableSize:
    def test_every_size_plays_three_rounds(self):
        for n in range(lb.MIN_SEATS, lb.MAX_SEATS + 1):
            assert lb.plan_for(n) == {"seats": n, "rounds": 2, "turns": 8}

    def test_a_four_seat_game(self):
        rng = random.Random(2)
        g = {"players": [lb.new_player("h", "Hana")], "status": "lobby", "seats": 4}
        lb.start(g, "good", rng)
        assert len(lb.players(g)) == 4
        now = lb._now()
        while g["status"] == "playing":
            now += dt.timedelta(seconds=60)
            lb.advance(g, now, rng)
        assert len(g["history"]) == 16 and len(lb.final_table(g)) == 4

    def test_old_tables_without_a_size_play_as_seven(self):
        assert lb.plan({})["seats"] == 7

    def test_opponents_hands_are_never_sent_but_their_locked_card_is_while_choosing(self):
        g = make_game(3)
        run_round(g, {"u0": [1, 5], "u1": [2, 6], "u2": [3, 7]}, {"u0": 1, "u1": 2, "u2": 3})
        seen = lb.state_view(g, "g", FakeUser("u1"))
        assert all(("hand" in p) == p["is_me"] for p in seen["players"])
        assert all("locked" not in p for p in seen["players"] if not p["is_me"])   # not during the result
        next_round(g)
        seen = lb.state_view(g, "g", FakeUser("u1"))
        others = {p["user_id"]: p for p in seen["players"] if not p["is_me"]}
        assert others["u0"]["locked"] == 5 and others["u2"]["locked"] == 7
        assert all("hand" not in p for p in others.values())                      # used cards stay hidden
        reveal_all(g, {"u0": [2, 3], "u1": [3, 4], "u2": [1, 2]})
        lb.advance(g, rng=random.Random(0))
        seen = lb.state_view(g, "g", FakeUser("u1"))
        assert g["phase"] == "play" and all("locked" not in p for p in seen["players"] if not p["is_me"])


class TestFeedback:
    def test_coaching_for_each_place(self):
        for place in (1, 2, 4):
            out = feedback.analyse("lone_bid", {"place": place, "seats": 4, "points": 7, "turns_won": 6,
                                                "turns_played": 24, "cancelled": 9, "best_win": 5})
            assert out["headline"] and out["stats"] and out["notes"]


class _Doc:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _CountingRef:
    def __init__(self, store, key, counts):
        self.store, self.key, self.counts = store, key, counts

    async def get(self):
        self.counts["get"] += 1
        return _Doc(self.store.get(self.key))

    async def set(self, data):
        self.counts["set"] += 1
        self.store[self.key] = data


class _CountingDB:
    def __init__(self):
        self.store, self.counts = {}, {"get": 0, "set": 0}

    def collection(self, _name):
        return self

    def document(self, key):
        return _CountingRef(self.store, key, self.counts)


class TestCache:
    def test_a_poll_that_changes_nothing_never_reaches_the_database(self, monkeypatch):
        import asyncio
        from app import db as db_module
        fake = _CountingDB()
        monkeypatch.setattr(db_module, "db", fake, raising=False)
        g = make_game(3)
        fake.store["t1"] = g

        async def go():
            await lb.state("t1", FakeUser("u0"))              # first read comes from Firestore
            for _ in range(20):
                await lb.state("t1", FakeUser("u1"))          # nothing due: memory only
            return dict(fake.counts)

        assert asyncio.run(go()) == {"get": 1, "set": 0}

    def test_changes_are_still_written_through(self, monkeypatch):
        import asyncio
        from app import db as db_module
        fake = _CountingDB()
        monkeypatch.setattr(db_module, "db", fake, raising=False)
        fake.store["t2"] = make_game(3)

        async def go():
            await lb.reveal("t2", lb.RevealRequest(cards=[1, 2]), FakeUser("u0"))
            return fake.counts["set"], fake.store["t2"]["reveals"].get("u0")

        assert asyncio.run(go()) == (1, [1, 2])

    def test_an_old_entry_is_read_again(self, monkeypatch):
        import asyncio
        from app import db as db_module
        fake = _CountingDB()
        monkeypatch.setattr(db_module, "db", fake, raising=False)
        fake.store["t3"] = make_game(3)

        async def go():
            await lb.store.get("t3")
            lb.store._entries["t3"].synced_at -= lb.store.refresh_seconds + 1
            await lb.store.get("t3")
            return fake.counts["get"]

        assert asyncio.run(go()) == 2


class TestPollingLogin:
    def test_a_sign_in_is_remembered_and_forgotten_on_demand(self, monkeypatch):
        import asyncio
        from app import auth

        calls = []

        async def fake_lookup(token, scopes=()):
            calls.append(token)
            user = FakeUser("u9", "nine")
            user.is_blacklisted = False
            return user

        class Req:
            cookies = {auth.COOKIE_NAME: "tok-abc"}

        monkeypatch.setattr(auth, "get_user_from_token", fake_lookup)
        auth.forget_users()

        async def go():
            for _ in range(5):
                user = await auth.current_user_for_polling(Req(), None)
            for _ in range(5):
                await auth.current_user(Req(), None)              # actions share the same memory
            return user.id

        assert asyncio.run(go()) == "u9" and len(calls) == 1
        auth.forget_users()                                        # an admin changed something
        asyncio.run(go())
        assert len(calls) == 2
