"""An in-memory stand-in for the async Firestore client.

Enough of the API for the app's game and account code: documents, sub-
collections, where/order_by/limit/select queries, get_all, batches and
Increment. Every read and write is counted (``ops``), and each round trip can
be made to wait (``latency``) so a load test sees what the real database costs:
0.1 s is what it was while the app ran in us-central1 and Firestore in eur3;
from europe-west1 it is far less, so 0.1 s is a deliberately harsh test.

Values are deep-copied in and out, as with the real client, so code that
changes a dict it read doesn't change the stored document.
"""

from __future__ import annotations

import asyncio
import copy
import datetime as dt
import itertools
import random
import time
import uuid
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

_ids = itertools.count(1)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _field(data: dict, path: str) -> Any:
    cur: Any = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _is_increment(v: Any) -> bool:
    return type(v).__name__ == "Increment" and hasattr(v, "_value")


def _is_delete(v: Any) -> bool:
    return type(v).__name__ == "Sentinel" and "DELETE" in repr(v).upper()


def _apply(dst: dict, path: str, value: Any) -> None:
    parts = path.split(".")
    cur = dst
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    last = parts[-1]
    if _is_delete(value):
        cur.pop(last, None)
    elif _is_increment(value):
        cur[last] = (cur.get(last) or 0) + value._value
    elif type(value).__name__ == "ArrayUnion":
        have = list(cur.get(last) or [])
        cur[last] = have + [v for v in value._values if v not in have]
    else:
        cur[last] = copy.deepcopy(value)


def _merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict) and not _is_increment(v):
            _merge(dst[k], v)
        else:
            _apply(dst, k, v)


class FakeSnapshot:
    def __init__(self, ref: "FakeDocRef", data: Optional[dict], fields: Optional[List[str]] = None):
        self.reference = ref
        self.id = ref.id
        self._data = data
        self._fields = fields
        self.update_time = _now()
        self.create_time = self.update_time

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> Optional[dict]:
        if self._data is None:
            return None
        out = copy.deepcopy(self._data)
        if self._fields:
            out = {k: v for k, v in out.items() if k in self._fields}
        return out

    def get(self, field: str) -> Any:
        return copy.deepcopy(_field(self._data or {}, field))


class FakeDocRef:
    def __init__(self, db: "FakeFirestore", path: Tuple[str, ...]):
        self._db = db
        self._path = path
        self.id = path[-1]

    @property
    def path(self) -> str:
        return "/".join(self._path)

    def collection(self, name: str) -> "FakeCollection":
        return FakeCollection(self._db, self._path + (name,))

    async def get(self, field_paths=None, **_):
        await self._db._rpc("read")
        return FakeSnapshot(self, self._db._docs.get(self._path), field_paths)

    async def set(self, data: dict, merge: bool = False, **_):
        await self._db._rpc("write")
        self._db._set(self._path, data, merge)

    async def create(self, data: dict, **_):
        await self._db._rpc("write")
        if self._path in self._db._docs:
            raise ValueError("Document already exists")
        self._db._set(self._path, data, False)

    async def update(self, data: dict, **_):
        await self._db._rpc("write")
        self._db._update(self._path, data)

    async def delete(self, **_):
        await self._db._rpc("write")
        self._db._docs.pop(self._path, None)


class FakeAggregate:
    def __init__(self, query: "FakeQuery"):
        self._q = query

    async def get(self, **_):
        await self._q._db._rpc("read")
        n = len(self._q._match())

        class _R:
            value = n
        return [[_R()]]


class FakeQuery:
    def __init__(self, db: "FakeFirestore", path: Tuple[str, ...], filters=(), order=(), limit=None, fields=None):
        self._db = db
        self._path = path
        self._filters = tuple(filters)
        self._order = tuple(order)
        self._limit = limit
        self._fields = fields

    def _copy(self, **kw) -> "FakeQuery":
        args = dict(filters=self._filters, order=self._order, limit=self._limit, fields=self._fields)
        args.update(kw)
        return FakeQuery(self._db, self._path, **args)

    def where(self, field_path=None, op_string=None, value=None, *, filter=None):
        if filter is not None and hasattr(filter, "filters"):
            # Or(filters=[...]): any one of them matching is enough.
            alts = tuple((f.field_path, f.op_string, f.value) for f in filter.filters)
            return self._copy(filters=self._filters + (("__or__", alts, None),))
        if filter is not None:
            field_path, op_string, value = filter.field_path, filter.op_string, filter.value
        return self._copy(filters=self._filters + ((field_path, op_string, value),))

    def order_by(self, field: str, direction: Any = "ASCENDING"):
        return self._copy(order=self._order + ((field, "DESC" in str(direction).upper()),))

    def limit(self, n: int):
        return self._copy(limit=n)

    def select(self, fields):
        return self._copy(fields=list(fields))

    def count(self, **_):
        return FakeAggregate(self)

    def _match(self) -> List[Tuple[Tuple[str, ...], dict]]:
        n = len(self._path)
        rows = [(p, d) for p, d in self._db._docs.items() if len(p) == n + 1 and p[:n] == self._path]
        for field, op, value in self._filters:
            if field == "__or__":
                rows = [(p, d) for p, d in rows if any(_compare(_field(d, f), o, v) for f, o, v in op)]
                continue
            rows = [(p, d) for p, d in rows if _compare(_field(d, field), op, value)]
        for field, desc in reversed(self._order):
            rows = [r for r in rows if _field(r[1], field) is not None]
            rows.sort(key=lambda r: _field(r[1], field), reverse=desc)
        if self._limit is not None:
            rows = rows[: self._limit]
        return rows

    async def get(self, **_):
        await self._db._rpc("query")
        rows = self._match()
        self._db._burn(len(rows) * self._db.cpu_doc * (0.3 if self._fields else 1.0))
        return [FakeSnapshot(FakeDocRef(self._db, p), d, self._fields) for p, d in rows]

    async def stream(self, **_):
        await self._db._rpc("query")
        per_doc = self._db.cpu_doc * (0.3 if self._fields else 1.0)
        for i, (p, d) in enumerate(self._match()):
            self._db._burn(per_doc)
            if i % 20 == 19:
                await asyncio.sleep(0)          # the real stream yields between messages
            yield FakeSnapshot(FakeDocRef(self._db, p), d, self._fields)


def _compare(have: Any, op: str, want: Any) -> bool:
    try:
        if op == "==":
            return have == want
        if op == "!=":
            return have is not None and have != want
        if op == "in":
            return have in want
        if op == "not-in":
            return have is not None and have not in want
        if op in ("array_contains", "array-contains"):
            return isinstance(have, list) and want in have
        if op in ("array_contains_any", "array-contains-any"):
            return isinstance(have, list) and any(w in have for w in want)
        if have is None:
            return False
        return {"<": have < want, "<=": have <= want, ">": have > want, ">=": have >= want}[op]
    except TypeError:
        return False


class FakeCollection(FakeQuery):
    def __init__(self, db: "FakeFirestore", path: Tuple[str, ...]):
        super().__init__(db, path)
        self.id = path[-1]

    def document(self, doc_id: Optional[str] = None) -> FakeDocRef:
        return FakeDocRef(self._db, self._path + (doc_id or uuid.uuid4().hex[:20],))

    async def add(self, data: dict, document_id: Optional[str] = None):
        ref = self.document(document_id)
        await ref.set(data)
        return _now(), ref


class FakeBatch:
    def __init__(self, db: "FakeFirestore"):
        self._db = db
        self._ops: List[Tuple[str, Tuple[str, ...], Any, bool]] = []

    def set(self, ref: FakeDocRef, data: dict, merge: bool = False):
        self._ops.append(("set", ref._path, data, merge))

    def update(self, ref: FakeDocRef, data: dict):
        self._ops.append(("update", ref._path, data, False))

    def delete(self, ref: FakeDocRef):
        self._ops.append(("delete", ref._path, None, False))

    async def commit(self):
        await self._db._rpc("write")
        for kind, path, data, merge in self._ops:
            if kind == "set":
                self._db._set(path, data, merge)
            elif kind == "update":
                self._db._update(path, data)
            else:
                self._db._docs.pop(path, None)
        self._ops = []


class FakeFirestore:
    """``latency`` seconds (plus up to ``jitter``) per round trip; ``ops``
    counts reads, queries and writes."""

    def __init__(self, latency: float = 0.0, jitter: float = 0.0, seed: int = 0, cpu: float = 0.0,
                 cpu_doc: float = 0.0):
        self._docs: Dict[Tuple[str, ...], dict] = {}
        self.latency = latency
        # CPU seconds each round trip burns, as the real client does decoding
        # (measured: ~1.3-3 ms per 6 KB game document on a laptop, ~2x that on
        # one Cloud Run vCPU). The load test sets it; unit tests leave it 0.
        self.cpu = cpu
        # ... and CPU seconds for each document a query returns: a scan of a
        # few thousand documents holds the event loop for a second or more
        # on the real client, which is what stalls everyone else's requests.
        self.cpu_doc = cpu_doc
        self.jitter = jitter
        self._rng = random.Random(seed)
        self.ops: Counter = Counter()

    def _burn(self, seconds: float) -> None:
        if seconds > 0:
            end = time.perf_counter() + seconds
            while time.perf_counter() < end:
                pass

    async def _rpc(self, kind: str) -> None:
        self.ops[kind] += 1
        self._burn(self.cpu)
        wait = self.latency + (self._rng.random() * self.jitter if self.jitter else 0)
        if wait:
            await asyncio.sleep(wait)
        else:
            await asyncio.sleep(0)

    def _set(self, path, data: dict, merge: bool) -> None:
        if merge and path in self._docs:
            _merge(self._docs[path], data)
        else:
            fresh: dict = {}
            _merge(fresh, data)
            self._docs[path] = fresh

    def _update(self, path, data: dict) -> None:
        if path not in self._docs:
            raise KeyError(f"No document to update: {'/'.join(path)}")
        for k, v in data.items():
            _apply(self._docs[path], k, v)

    def collection(self, name: str) -> FakeCollection:
        return FakeCollection(self, (name,))

    def document(self, path: str) -> FakeDocRef:
        return FakeDocRef(self, tuple(path.split("/")))

    def batch(self) -> FakeBatch:
        return FakeBatch(self)

    async def get_all(self, refs, field_paths=None, **_):
        refs = list(refs)
        await self._rpc("read")
        for ref in refs:
            yield FakeSnapshot(ref, self._docs.get(ref._path), field_paths)

    async def close(self):
        return None

    # Test helpers
    def put(self, path: str, data: dict) -> None:
        self._set(tuple(path.split("/")), data, False)

    def peek_all(self, collection: str) -> Dict[str, dict]:
        """Every document directly in ``collection`` (id -> data)."""
        n = len(collection.split("/"))
        return {p[-1]: copy.deepcopy(d) for p, d in self._docs.items()
                if len(p) == n + 1 and "/".join(p[:n]) == collection}

    def peek(self, path: str) -> Optional[dict]:
        d = self._docs.get(tuple(path.split("/")))
        return copy.deepcopy(d) if d is not None else None
