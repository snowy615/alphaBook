"""app/live.py: the in-memory store every live game keeps its tables in."""

import asyncio

import pytest
from fastapi import HTTPException

from app import db as db_module
from app import live
from tests.fakefs import FakeFirestore


@pytest.fixture
def fs(monkeypatch):
    fake = FakeFirestore()
    monkeypatch.setattr(db_module, "db", fake, raising=False)
    return fake


@pytest.fixture
def store():
    s = live.LiveStore("test_tables", missing="No such table", min_write_gap=0.0)
    yield s
    s.clear()
    live.STORES.remove(s)


def behind(monkeypatch):
    monkeypatch.setattr(live, "WRITE_BEHIND", True)


class TestReading:
    def test_polls_read_the_database_once(self, fs, store):
        fs.put("test_tables/t1", {"n": 1})

        async def go():
            await asyncio.gather(*(store.get("t1") for _ in range(50)))   # a burst on a cold table
            for _ in range(50):
                await store.get("t1")
        asyncio.run(go())
        assert fs.ops["read"] == 1

    def test_a_missing_table_is_a_404_and_is_remembered(self, fs, store):
        async def go():
            for _ in range(10):
                with pytest.raises(HTTPException) as exc:
                    await store.get("nope")
                assert exc.value.status_code == 404 and exc.value.detail == "No such table"
        asyncio.run(go())
        assert fs.ops["read"] == 1                     # a dead link polled every second doesn't hit Firestore

    def test_a_clean_table_is_read_again_after_a_while(self, fs, store):
        fs.put("test_tables/t1", {"n": 1})

        async def go():
            await store.get("t1")
            fs.put("test_tables/t1", {"n": 2})          # another revision wrote it (a deploy)
            store._entries["t1"].synced_at -= store.refresh_seconds + 1
            return await store.get("t1")
        assert asyncio.run(go()) == {"n": 2}

    def test_find_looks_in_memory_first_then_firestore(self, fs, store):
        fs.put("test_tables/a", {"join_code": "ABC", "status": "lobby"})

        async def go():
            first = await store.find("join_code", "ABC", status="lobby")
            async with store.edit("a") as g:
                g["status"] = "playing"                  # memory is ahead of Firestore here
            return first, await store.find("join_code", "ABC", status="lobby")
        assert asyncio.run(go()) == ("a", None)


class TestEditing:
    def test_a_refused_change_leaves_the_table_alone(self, fs, store):
        fs.put("test_tables/t1", {"players": ["amy"]})

        async def go():
            with pytest.raises(HTTPException):
                async with store.edit("t1") as g:
                    g["players"].append("bo")
                    raise HTTPException(400, "full")
            return await store.get("t1")
        assert asyncio.run(go()) == {"players": ["amy"]}
        assert fs.ops["write"] == 0

    def test_no_change_means_no_write(self, fs, store):
        fs.put("test_tables/t1", {"n": 1})

        async def go():
            async with store.edit("t1") as g:
                g["n"] = 1
        asyncio.run(go())
        assert fs.ops["write"] == 0

    def test_simultaneous_changes_are_never_lost(self, fs, store, monkeypatch):
        fs.latency = 0.002                               # real awaits, so requests interleave
        fs.put("test_tables/t1", {"answers": {}})
        behind(monkeypatch)

        async def answer(i):
            async with store.edit("t1") as g:
                await asyncio.sleep(0)                   # e.g. scoring something in the middle
                g["answers"][f"p{i}"] = i

        async def go():
            await asyncio.gather(*(answer(i) for i in range(40)))
            await store.flush()
        asyncio.run(go())
        assert len(fs.peek("test_tables/t1")["answers"]) == 40

    def test_what_get_returns_is_replaced_not_changed(self, fs, store):
        fs.put("test_tables/t1", {"n": 1})

        async def go():
            before = await store.get("t1")
            async with store.edit("t1") as g:
                g["n"] = 2
            return before, await store.get("t1")
        before, after = asyncio.run(go())
        assert before == {"n": 1} and after == {"n": 2}  # a view built from `before` stays consistent


class TestWriting:
    def test_changes_reach_firestore_in_the_background_merged(self, fs, store, monkeypatch):
        fs.latency = 0.01
        fs.put("test_tables/t1", {"n": 0})
        behind(monkeypatch)

        async def go():
            for i in range(1, 21):
                async with store.edit("t1") as g:        # returns at once: nobody waits on Firestore
                    g["n"] = i
            await store.flush()
        asyncio.run(go())
        assert fs.peek("test_tables/t1") == {"n": 20}
        assert fs.ops["write"] < 20                      # merged while one was on its way

    def test_durable_waits_for_the_write(self, fs, store, monkeypatch):
        fs.put("test_tables/t1", {"n": 0})
        behind(monkeypatch)

        async def go():
            async with store.edit("t1", durable=True) as g:
                g["n"] = 5
            return fs.peek("test_tables/t1")
        assert asyncio.run(go()) == {"n": 5}

    def test_a_failed_write_is_retried(self, fs, store, monkeypatch):
        fs.put("test_tables/t1", {"n": 0})
        behind(monkeypatch)
        real = fs._set
        fails = {"left": 2}

        def flaky(path, data, merge):
            if path[0] == "test_tables" and fails["left"]:
                fails["left"] -= 1
                raise RuntimeError("Firestore unavailable")
            real(path, data, merge)
        monkeypatch.setattr(fs, "_set", flaky)
        monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

        async def go():
            async with store.edit("t1") as g:
                g["n"] = 7
            for _ in range(50):
                await _real_sleep(0)
                if not store._entries["t1"].dirty:
                    break
            return fs.peek("test_tables/t1")
        assert asyncio.run(go()) == {"n": 7}
        assert store.write_errors == 2

    def test_flush_writes_everything_pending(self, fs, store, monkeypatch):
        fs.latency = 0.01
        behind(monkeypatch)

        async def go():
            for i in range(5):
                fs.put(f"test_tables/t{i}", {"n": 0})
                async with store.edit(f"t{i}") as g:
                    g["n"] = i + 1
            await live.flush_all()
        asyncio.run(go())
        assert [fs.peek(f"test_tables/t{i}")["n"] for i in range(5)] == [1, 2, 3, 4, 5]

    def test_create_writes_at_once(self, fs, store):
        async def go():
            return await store.create({"status": "lobby"})
        gid = asyncio.run(go())
        assert fs.peek(f"test_tables/{gid}") == {"status": "lobby"}


class TestMemory:
    def test_idle_tables_are_dropped_and_come_back(self, fs, store):
        store.max_games = 4

        async def go():
            for i in range(10):
                fs.put(f"test_tables/t{i}", {"n": i})
                await store.get(f"t{i}")
            for e in store._entries.values():
                e.used_at -= store.idle_seconds + 1
            fs.put("test_tables/t10", {"n": 10})
            await store.get("t10")                        # the next read trims
            kept = len(store._entries)
            return kept, await store.get("t0")
        kept, t0 = asyncio.run(go())
        assert kept <= 4 and t0 == {"n": 0}

    def test_unsaved_tables_are_never_dropped(self, fs, store, monkeypatch):
        store.max_games = 2
        behind(monkeypatch)
        monkeypatch.setattr(store, "_writer", _never_writes)

        async def go():
            for i in range(6):
                fs.put(f"test_tables/t{i}", {"n": 0})
                async with store.edit(f"t{i}") as g:
                    g["n"] = 1
            store._trim()
            return sum(1 for e in store._entries.values() if e.dirty)
        assert asyncio.run(go()) == 6


class TestAdmin:
    def test_store_for_finds_a_games_store(self, store):
        assert live.store_for("test_tables") is store and live.store_for("nothing") is None

    def test_admin_pause_goes_through_the_store(self, fs, monkeypatch):
        from app import admin, headline
        fs.put("headline_games/g1", {"status": "lobby", "players": []})

        async def go():
            await headline.store.get("g1")                       # in memory, as during a game
            await admin.pause_game_typed("headline", "g1", admin=None)
            return (await headline.store.get("g1")).get("is_paused"), fs.peek("headline_games/g1").get("is_paused")
        assert asyncio.run(go()) == (True, True)


_real_sleep = asyncio.sleep


async def _fast_sleep(_seconds, result=None):
    await _real_sleep(0)
    return result


async def _never_writes(_game_id):
    return None
