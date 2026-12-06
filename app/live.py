"""Live games: the state layer every multiplayer game uses.
============================================================

Read docs/LIVE_GAMES.md before writing a new game. In short:

A game table is polled by every player about once a second, so a busy evening
is hundreds of requests a second, and the database (Firestore, in Europe; the
app runs in the US) is ~0.1 s away. In November 2026 fifty people at Lone Bid
took the site down because each poll waited on that round trip behind a lock.
So, for a game:

* **Polls never touch the database.** ``await store.get(id)`` returns the
  table from memory (it's read from Firestore once, then kept). The app runs on
  exactly one Cloud Run instance, so memory is the truth. A poll that finds a
  timer due takes ``store.edit`` to move the game on, nothing more.
* **Every change goes through ``store.edit``**, one at a time per table, so two
  players acting at once can't overwrite each other::

      async with store.edit(game_id) as game:
          if game["status"] != "playing":
              raise HTTPException(400, "...")    # nothing is saved
          game["turn"] += 1                      # saved when the block ends

  The block works on a copy: raise and the table is untouched. If the copy
  changed, it replaces the table and is written to Firestore in the
  background: requests don't wait on the database, writes to one table go in
  order and are merged while one is on its way, and a failed write is retried.
  Pass ``durable=True`` to wait for the write (game over, results).
* **What ``get`` returns is shared: never change it.** Build views from it.
* ``store.flush()`` writes everything still pending (the app does this when it
  shuts down, and tests use it to see what reached the database).

Tables nobody has touched for ``idle_seconds`` are dropped from memory (they're
safe in Firestore and come back on the next read).
"""

from __future__ import annotations

import asyncio
import copy
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import HTTPException

from app import db as db_module

log = logging.getLogger("alphabook.live")

STORES: List["LiveStore"] = []          # every store, for flush_all() and stats()

# Off in tests (see tests/conftest.py): each test runs its requests in a fresh
# event loop, so a write left to the background could be cut off; tests then
# see every change in the database as soon as the request returns.
WRITE_BEHIND = True


@dataclass
class _Entry:
    game: dict
    version: int = 0                    # bumped on every change
    written: int = 0                    # the version Firestore has
    synced_at: float = field(default_factory=time.monotonic)   # last read or write
    used_at: float = field(default_factory=time.monotonic)

    @property
    def dirty(self) -> bool:
        return self.written != self.version


class LiveStore:
    """One collection of live games (one per game type)."""

    def __init__(self, collection: str, *, missing: str = "Game not found",
                 refresh_seconds: float = 20.0, idle_seconds: float = 15 * 60,
                 max_games: int = 1000, min_write_gap: float = 0.2, miss_seconds: float = 5.0):
        self.collection = collection
        self.missing = missing
        # A clean table is re-read after this long, so if two app revisions
        # overlap for a moment during a deploy, the new one catches up.
        self.refresh_seconds = refresh_seconds
        self.idle_seconds = idle_seconds
        self.max_games = max_games
        # Firestore takes about one write a second per document comfortably;
        # back-to-back changes are merged into one write at most this often.
        self.min_write_gap = min_write_gap
        # A table that doesn't exist is remembered as missing this long, so a
        # page polling a dead link doesn't reach Firestore every second.
        self.miss_seconds = miss_seconds
        self._missing: Dict[str, float] = {}
        self._entries: Dict[str, _Entry] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._loading: Dict[str, asyncio.Future] = {}
        self._writers: Dict[str, asyncio.Task] = {}
        self.write_errors = 0
        STORES.append(self)

    # ── Reading ─────────────────────────────────────────────────────────────

    def _ref(self, game_id: str):
        return db_module.db.collection(self.collection).document(game_id)

    async def get(self, game_id: str) -> dict:
        """The table, from memory. Shared: don't change it. 404 if there's none."""
        entry = self._entries.get(game_id)
        now = time.monotonic()
        if entry and (entry.dirty or game_id in self._locks and self._locks[game_id].locked()
                      or now - entry.synced_at < self.refresh_seconds):
            entry.used_at = now
            return entry.game
        missed = self._missing.get(game_id)
        if entry is None and missed and now - missed < self.miss_seconds:
            raise HTTPException(404, self.missing)
        return (await self._load(game_id)).game

    async def peek(self, game_id: str) -> Optional[dict]:
        """Like get, but None instead of a 404."""
        try:
            return await self.get(game_id)
        except HTTPException:
            return None

    async def _load(self, game_id: str) -> _Entry:
        # However many polls arrive for a table that isn't in memory, it's
        # read from Firestore once.
        pending = self._loading.get(game_id)
        if pending:
            return await asyncio.shield(pending)
        fut = asyncio.get_running_loop().create_future()
        self._loading[game_id] = fut
        try:
            snap = await self._ref(game_id).get()
            entry = self._entries.get(game_id)
            if entry and entry.dirty:                  # changed while we were reading: ours is newer
                result = entry
            elif not snap.exists:
                self._entries.pop(game_id, None)
                if len(self._missing) > 5000:
                    self._missing.clear()
                self._missing[game_id] = time.monotonic()
                raise HTTPException(404, self.missing)
            else:
                result = self._entries[game_id] = _Entry(game=snap.to_dict() or {})
                self._trim()
            result.used_at = result.synced_at = time.monotonic()
            fut.set_result(result)
            return result
        except BaseException as exc:
            fut.set_exception(exc)
            fut.exception()                            # mark retrieved: callers get it via the raise
            raise
        finally:
            self._loading.pop(game_id, None)

    def cached(self) -> Dict[str, dict]:
        """Every table in memory (id -> table). Shared: don't change them."""
        return {gid: e.game for gid, e in self._entries.items()}

    async def find(self, field_name: str, value: Any, **also: Any) -> Optional[str]:
        """The id of a table whose ``field_name`` equals ``value`` (and each of
        ``also``), e.g. find("join_code", code, status="lobby"). Memory first,
        then Firestore."""
        want = {field_name: value, **also}
        for gid, game in self.cached().items():
            if all(game.get(k) == v for k, v in want.items()):
                return gid
        q = db_module.db.collection(self.collection)
        for k, v in want.items():
            q = q.where(k, "==", v)
        docs = await q.limit(5).get()
        for d in docs:
            game = self._entries[d.id].game if d.id in self._entries else (d.to_dict() or {})
            if all(game.get(k) == v for k, v in want.items()):   # memory may be newer than Firestore
                return d.id
        return None

    # ── Changing ────────────────────────────────────────────────────────────

    def lock(self, game_id: str) -> asyncio.Lock:
        return self._locks.setdefault(game_id, asyncio.Lock())

    @asynccontextmanager
    async def edit(self, game_id: str, *, durable: bool = False) -> AsyncIterator[dict]:
        """Change a table, one change at a time (see the module docstring)."""
        async with self.lock(game_id):
            current = await self.get(game_id)
            work = copy.deepcopy(current)
            yield work
            if work != current:
                self._commit(game_id, work)
                if durable or not WRITE_BEHIND:
                    await self._write_now(game_id)

    async def create(self, game: dict, game_id: Optional[str] = None) -> str:
        """Add a table and wait for it to be written. Returns its id."""
        ref = self._ref(game_id) if game_id else db_module.db.collection(self.collection).document()
        await ref.set(game)
        entry = self._entries[ref.id] = _Entry(game=copy.deepcopy(game))
        entry.synced_at = time.monotonic()
        self._missing.pop(ref.id, None)
        self._trim()
        return ref.id

    async def delete(self, game_id: str) -> None:
        """Remove a table from memory and Firestore."""
        async with self.lock(game_id):
            task = self._writers.pop(game_id, None)
            if task:
                task.cancel()
            self._entries.pop(game_id, None)
            await self._ref(game_id).delete()

    def _commit(self, game_id: str, game: dict) -> None:
        entry = self._entries.get(game_id)
        if entry is None:
            entry = self._entries[game_id] = _Entry(game=game, version=1)
        else:
            entry.game = game
            entry.version += 1
        entry.used_at = time.monotonic()
        task = self._writers.get(game_id)
        if task is None or task.done():
            self._writers[game_id] = asyncio.create_task(self._writer(game_id))

    async def _write_now(self, game_id: str) -> None:
        task = self._writers.get(game_id)
        if task and not task.done():
            await asyncio.shield(task)
        entry = self._entries.get(game_id)
        if entry and entry.dirty:                    # the writer gave up for now: try once more, here
            await self._write_once(game_id, entry)

    async def _write_once(self, game_id: str, entry: _Entry) -> None:
        version, data = entry.version, entry.game    # tables are replaced, never changed, so this stays put
        await self._ref(game_id).set(data)
        entry.written = max(entry.written, version)
        entry.synced_at = time.monotonic()

    async def _writer(self, game_id: str) -> None:
        """Writes a table's latest version until Firestore has it; one per table."""
        delay = 0.5
        last = 0.0
        while True:
            entry = self._entries.get(game_id)
            if entry is None or not entry.dirty:
                return
            gap = self.min_write_gap - (time.monotonic() - last)
            if gap > 0:
                await asyncio.sleep(gap)
                continue
            last = time.monotonic()
            try:
                await self._write_once(game_id, entry)
                delay = 0.5
            except asyncio.CancelledError:
                raise
            except Exception as exc:                 # Firestore hiccup: keep the table, try again
                self.write_errors += 1
                log.warning("live: writing %s/%s failed (%s); retrying in %.1fs",
                            self.collection, game_id, exc, delay)
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)

    async def flush(self) -> None:
        """Wait until every change has reached Firestore."""
        for _ in range(3):
            pending = [gid for gid, e in self._entries.items() if e.dirty]
            if not pending:
                return
            for gid in pending:
                try:
                    await self._write_now(gid)
                except Exception as exc:
                    log.error("live: could not flush %s/%s: %s", self.collection, gid, exc)

    def _trim(self) -> None:
        if len(self._entries) <= self.max_games // 2:
            return
        now = time.monotonic()
        for gid, e in list(self._entries.items()):
            if not e.dirty and now - e.used_at > self.idle_seconds and not self.lock(gid).locked():
                self._entries.pop(gid, None)
                self._locks.pop(gid, None)
        if len(self._entries) > self.max_games:
            clean = sorted((e.used_at, gid) for gid, e in self._entries.items()
                           if not e.dirty and not self.lock(gid).locked())
            for _, gid in clean[: len(self._entries) - self.max_games]:
                self._entries.pop(gid, None)
                self._locks.pop(gid, None)

    def stats(self) -> Dict[str, Any]:
        return {"collection": self.collection, "in_memory": len(self._entries),
                "unsaved": sum(1 for e in self._entries.values() if e.dirty),
                "write_errors": self.write_errors}

    def clear(self) -> None:
        """Forget everything (tests)."""
        for task in self._writers.values():
            task.cancel()
        self._entries.clear()
        self._locks.clear()
        self._loading.clear()
        self._writers.clear()
        self._missing.clear()


def store_for(collection: str) -> Optional[LiveStore]:
    """The store that owns ``collection``, if it's a live game's. Code outside
    the game (admin tools) must change those tables through it, or the copy in
    memory would overwrite what it wrote."""
    return next((s for s in STORES if s.collection == collection), None)


async def flush_all() -> None:
    for store in STORES:
        await store.flush()


def stats() -> List[Dict[str, Any]]:
    return [s.stats() for s in STORES]
