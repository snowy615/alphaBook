"""Load test: many people playing at once, against the real app.

    venv/bin/python -m loadtest.run --players 200 --seconds 60
    venv/bin/python -m loadtest.run --players 200 --games lone_bid,toxic_flow

Starts loadtest/server.py (the production app on a fake Firestore with a
realistic 0.1 s per round trip) in its own process, then plays: every simulated
person sits at a table, polls it the way the browser does (one request at a
time, a second apart) and acts a few seconds into each phase. Tables are split
across the games given, and a finished game is followed by a new one.

Reports latency per endpoint, errors, requests per second and how busy the
server's CPU was. Exit status 1 if the p95 of polls is over --p95 seconds or
more than 1% of requests failed, so it can gate a release.

The server runs on this machine, which is faster than one Cloud Run vCPU: as a
rule of thumb, treat the CPU figure as about 2x on Cloud Run.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Dict, List

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "loadtest-secret")

from app.auth import COOKIE_NAME, create_token  # noqa: E402

POLL_SECONDS = 1.0


class Stats:
    def __init__(self):
        self.lat: Dict[str, List[float]] = defaultdict(list)
        self.status: Dict[str, Counter] = defaultdict(Counter)
        self.errors: Counter = Counter()
        self.started = time.monotonic()

    def add(self, key: str, seconds: float, status: int):
        self.lat[key].append(seconds)
        self.status[key][status] += 1


class Player:
    def __init__(self, uid: str, base: str, stats: Stats):
        self.uid = uid
        self.stats = stats
        self.http = httpx.AsyncClient(base_url=base, cookies={COOKIE_NAME: create_token(uid)},
                                      timeout=httpx.Timeout(30.0))

    async def call(self, method: str, path: str, key: str, json=None):
        t = time.monotonic()
        try:
            r = await self.http.request(method, path, json=json)
        except httpx.HTTPError as exc:
            self.stats.add(key, time.monotonic() - t, 599)
            self.stats.errors[f"{key}: {type(exc).__name__}"] += 1
            return None
        self.stats.add(key, time.monotonic() - t, r.status_code)
        if r.status_code >= 500 or r.status_code == 429:
            self.stats.errors[f"{key}: {r.status_code}"] += 1
        try:
            return r.json() if r.status_code < 300 else None
        except ValueError:
            return None

    async def close(self):
        await self.http.aclose()


def think(lo=0.5, hi=4.0) -> float:
    return random.uniform(lo, hi)


# ── Games ────────────────────────────────────────────────────────────────────
# Each table() plays one table until `stop` is set: it sets up a game with its
# players and then runs one poll loop per player. Polls are keyed "<game> poll"
# and actions "<game> <action>".

async def lone_bid_table(players: List[Player], stop: asyncio.Event):
    host = players[0]
    while not stop.is_set():
        made = await host.call("POST", "/lone-bid/create", "lone_bid create", {"seats": len(players)})
        if not made:
            await asyncio.sleep(2)
            continue
        gid, code = made["game_id"], made["join_code"]
        for p in players[1:]:
            await p.call("POST", "/lone-bid/join", "lone_bid join", {"join_code": code})
        await host.call("POST", f"/lone-bid/game/{gid}/start", "lone_bid start", {"bot_level": "normal"})
        await asyncio.gather(*(lone_bid_seat(p, gid, p is host, stop) for p in players))


async def lone_bid_seat(p: Player, gid: str, is_host: bool, stop: asyncio.Event):
    acted = set()
    while not stop.is_set():
        s = await p.call("GET", f"/lone-bid/game/{gid}/state", "lone_bid poll")
        if s:
            if s.get("status") == "finished":
                return
            my = s.get("my") or {}
            key = (s.get("round"), s.get("turn"), s.get("phase"))
            if key not in acted and my.get("status") == "active":
                if s.get("phase") == "reveal" and not my.get("revealed") and my.get("available"):
                    acted.add(key)
                    asyncio.create_task(_later(think(), p.call, "POST", f"/lone-bid/game/{gid}/reveal",
                                               "lone_bid reveal", {"cards": random.sample(my["available"], min(2, len(my["available"])))}))
                elif s.get("phase") == "play" and my.get("revealed") and my.get("played") is None:
                    acted.add(key)
                    asyncio.create_task(_later(think(), p.call, "POST", f"/lone-bid/game/{gid}/play",
                                               "lone_bid play", {"card": random.choice(my["revealed"])}))
                elif s.get("phase") == "result" and is_host:
                    acted.add(key)
                    asyncio.create_task(_later(think(2, 5), p.call, "POST", f"/lone-bid/game/{gid}/next",
                                               "lone_bid next", {"round": s.get("round"), "turn": s.get("turn")}))
        await asyncio.sleep(POLL_SECONDS)


async def _later(delay: float, fn: Callable, *args):
    await asyncio.sleep(delay)
    if not STOP.is_set():
        await fn(*args)


STOP = asyncio.Event()


# The other games: the host sets a table up, everyone polls at the page's own
# rate, and each player now and then does the game's commonest move.

async def generic_table(players: List[Player], stop: asyncio.Event, *, name: str, prefix: str, poll_s: float,
                        create: dict = None, start_path: str = "start", after_start=None, act=None,
                        state_path: str = "state"):
    host = players[0]
    while not stop.is_set():
        made = await host.call("POST", f"{prefix}/create", f"{name} create", create)
        if not made:
            await asyncio.sleep(2)
            continue
        gid, code = made["game_id"], made.get("join_code")
        for p in players[1:]:
            await p.call("POST", f"{prefix}/join", f"{name} join", {"join_code": code})
        if start_path:
            await host.call("POST", f"{prefix}/game/{gid}/{start_path}", f"{name} start")
        if after_start:
            await after_start(host, gid)

        async def seat(p: Player, i: int):
            n = 0
            while not stop.is_set():
                s = await p.call("GET", f"{prefix}/game/{gid}/{state_path}", f"{name} poll")
                n += 1
                if act and s is not None and n % 5 == i % 5:
                    asyncio.create_task(_later(think(0, 1), act, p, gid, s, i))
                await asyncio.sleep(poll_s)
        await asyncio.gather(*(seat(p, i) for i, p in enumerate(players)))


async def _headline_trade(p, gid, s, i):
    await p.call("POST", f"/headline/game/{gid}/trade", "headline trade", {"position": random.randint(-10, 10) * 50})


async def _mm_answer(p, gid, s, i):
    qs = s.get("questions") or []
    done = {a["index"] for a in (s.get("my_results") or {}).get("answers", [])}
    left = [k for k in range(len(qs)) if k not in done]
    if left:
        await p.call("POST", f"/mental-math/game/{gid}/answer", "mental_math answer",
                     {"question_index": left[0], "answer": str(random.randint(1, 50))})


async def _poker_round(host, gid):
    await host.call("POST", f"/poker-auction/game/{gid}/advance", "poker_auction advance")


async def _poker_bid(p, gid, s, i):
    if s.get("round_phase") == "bidding":
        await p.call("POST", f"/poker-auction/game/{gid}/bid", "poker_auction bid", {"amount": 5 * random.randint(0, 10)})


async def _fives_round(host, gid):
    await host.call("POST", f"/5os/game/{gid}/advance", "fiveos advance")


async def _fives_submit(p, gid, s, i):
    if str(s.get("status", "")).startswith("round_") and not s.get("my_submissions"):
        await p.call("POST", f"/5os/game/{gid}/submit", "fiveos submit",
                     {"est_q1": random.randint(0, 60), "est_q2": random.randint(-20, 20), "est_q3": random.randint(60, 140)})


def _game(name, prefix, poll_s, seats, **kw):
    return {"seats": seats,
            "table": lambda players, stop: generic_table(players, stop, name=name, prefix=prefix, poll_s=poll_s, **kw)}


GAMES: Dict[str, Dict] = {
    "lone_bid": {"table": lone_bid_table, "seats": 4},
    "toxic_flow": _game("toxic_flow", "/toxic-flow", 1.0, 5),
    "dark_pool": _game("dark_pool", "/dark-pool", 1.2, 4),
    "headline": _game("headline", "/headline", 1.0, 10, create={"template": "tech_ipo"}, act=_headline_trade),
    "mental_math": _game("mental_math", "/mental-math", 1.5, 10, act=_mm_answer,
                         create={"question_types": ["addition", "multiplication"], "difficulty": "easy",
                                 "num_questions": 20, "time_per_question": 20}),
    "poker_auction": _game("poker_auction", "/poker-auction", 2.0, 6, after_start=_poker_round, act=_poker_bid),
    "fiveos": _game("fiveos", "/5os", 3.0, 8, start_path=None, after_start=_fives_round, act=_fives_submit),
}


# ── Browsing and trading ─────────────────────────────────────────────────────
# People who aren't at a game table: they watch the market lobby and the
# leaderboard, check their own P&L and scorecard, and place orders on the
# main market, the way the pages do it. Keyed "site ..." in the report; the
# lobby and leaderboard polls count as polls for the pass mark.

SITE_SYMBOLS = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA"]


async def site_visitor(p: Player, stop: asyncio.Event):
    await asyncio.sleep(random.uniform(0, 5))
    live = "/api/market/live?symbols=" + ",".join(SITE_SYMBOLS)
    n = 0
    while not stop.is_set():
        n += 1
        await p.call("GET", live, "site lobby poll")
        if n % 5 == 1:
            await p.call("GET", "/api/leaderboard", "site leaderboard poll")
        if n % 7 == 2:
            await p.call("GET", "/api/me/scorecard", "site scorecard")
        if n % 4 == 3:
            await p.call("GET", "/me/summary", "site my pnl")
        if n % 3 == 0:
            sym = random.choice(SITE_SYMBOLS)
            side = random.choice(["BUY", "SELL"])
            px = round(100 + random.uniform(-0.5, 0.5), 2)
            await p.call("POST", "/orders", "site order", {"symbol": sym, "side": side, "price": str(px), "qty": "1"})
        await asyncio.sleep(2.0)


# ── Running ──────────────────────────────────────────────────────────────────

def pct(xs: List[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def cpu_seconds(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "cputime=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    if not out:
        return 0.0
    parts = [float(x) for x in out.replace("-", ":").split(":")]
    secs = 0.0
    for x in parts:
        secs = secs * 60 + x
    return secs


async def wait_up(base: str, proc: subprocess.Popen):
    async with httpx.AsyncClient(base_url=base) as c:
        for _ in range(200):
            if proc.poll() is not None:
                raise SystemExit("The load-test server exited; run loadtest/server.py by hand to see why.")
            try:
                await c.get("/__loadtest/ops")
                return
            except httpx.HTTPError:
                await asyncio.sleep(0.1)
    raise SystemExit("The load-test server didn't start")


async def main_async(args) -> int:
    games = [g.strip() for g in args.games.split(",") if g.strip()]
    unknown = [g for g in games if g not in GAMES]
    if unknown:
        raise SystemExit(f"Unknown game(s): {', '.join(unknown)}. Known: {', '.join(GAMES)}")
    base = f"http://127.0.0.1:{args.port}"
    proc = None
    if not args.external:
        proc = subprocess.Popen([sys.executable, "-m", "loadtest.server", "--port", str(args.port),
                                 "--latency", str(args.latency), "--cpu", str(args.cpu),
                                 "--users", str(args.players + args.visitors + 10),
                                 "--trades", str(args.trades)], cwd=str(ROOT))
        await wait_up(base, proc)
    stats = Stats()
    stop = STOP
    people = [Player(f"u{i}", base, stats) for i in range(args.players)]
    tables = []
    i = 0
    gi = 0
    while i < len(people):
        game = GAMES[games[gi % len(games)]]
        seats = people[i:i + game["seats"]]
        i += game["seats"]
        gi += 1
        if len(seats) < 2:
            break
        tables.append(game["table"](seats, stop))
    cpu0, t0 = (cpu_seconds(proc.pid) if proc else 0.0), time.monotonic()
    async def staggered(k, coro):
        await asyncio.sleep(args.ramp * k / max(1, len(tables)))
        await coro
    runners = [asyncio.create_task(staggered(k, t)) for k, t in enumerate(tables)]
    visitors = [Player(f"u{args.players + i}", base, stats) for i in range(args.visitors)]
    people += visitors
    runners += [asyncio.create_task(site_visitor(v, stop)) for v in visitors]

    async def report():
        last = 0
        while not stop.is_set():
            await asyncio.sleep(10)
            n = sum(len(v) for v in stats.lat.values())
            polls = [x for k, v in stats.lat.items() if k.endswith(" poll") for x in v[-2000:]]
            print(f"  t={time.monotonic() - t0:5.0f}s  {(n - last) / 10:6.1f} req/s  poll p95 {pct(polls, .95):.2f}s"
                  f"  errors {sum(stats.errors.values())}", flush=True)
            last = n

    rep = asyncio.create_task(report())
    await asyncio.sleep(args.seconds)
    stop.set()
    wall = time.monotonic() - t0
    cpu = (cpu_seconds(proc.pid) - cpu0) if proc else 0.0
    rep.cancel()
    await asyncio.wait(runners, timeout=15)
    ops = {}
    try:
        async with httpx.AsyncClient(base_url=base) as c:
            ops = (await c.get("/__loadtest/ops")).json()
    except httpx.HTTPError:
        pass
    for p in people:
        await p.close()
    if proc:
        proc.terminate()

    total = sum(len(v) for v in stats.lat.values())
    failed = sum(n for k, c in stats.status.items() for s, n in c.items() if s >= 500 or s == 429)
    print(f"\n{args.players} players at {len(tables)} tables ({', '.join(games)}), "
          f"{args.visitors} browsing and trading, {wall:.0f}s, DB latency {args.latency:.2f}s")
    print(f"{total} requests, {total / wall:.1f}/s, {failed} failed ({100 * failed / max(1, total):.2f}%)")
    if proc:
        print(f"server CPU {100 * cpu / wall:.0f}% of one core (about {200 * cpu / wall:.0f}% on Cloud Run's 1 vCPU)")
    if ops:
        print(f"Firestore: {ops}  ({sum(ops.values()) / wall:.1f} round trips/s)")
    print(f"\n{'endpoint':28s} {'count':>7s} {'p50':>6s} {'p95':>6s} {'p99':>6s} {'max':>6s}  statuses")
    for k in sorted(stats.lat):
        v = stats.lat[k]
        print(f"{k:28s} {len(v):7d} {statistics.median(v):6.2f} {pct(v, .95):6.2f} {pct(v, .99):6.2f} {max(v):6.2f}  "
              f"{dict(stats.status[k])}")
    if stats.errors:
        print("\nerrors:", dict(stats.errors.most_common(10)))
    polls = [x for k, v in stats.lat.items() if k.endswith(" poll") for x in v]
    bad = pct(polls, .95) > args.p95 or failed > 0.01 * total
    print("\nRESULT:", "FAIL" if bad else "PASS", f"(poll p95 {pct(polls, .95):.2f}s, limit {args.p95}s)")
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--players", type=int, default=100)
    ap.add_argument("--visitors", type=int, default=0, help="people browsing the lobby/leaderboard and trading")
    ap.add_argument("--trades", type=int, default=0, help="past trades to seed (the live site has a few thousand)")
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--games", default=",".join(GAMES))
    ap.add_argument("--latency", type=float, default=0.1, help="seconds per Firestore round trip")
    ap.add_argument("--cpu", type=float, default=0.002, help="CPU seconds per Firestore round trip (the real "
                    "client's decoding; measured ~1.3-3 ms on a laptop)")
    ap.add_argument("--ramp", type=float, default=10, help="seconds over which tables arrive (0: all at once)")
    ap.add_argument("--port", type=int, default=8890)
    ap.add_argument("--p95", type=float, default=0.5, help="fail if poll p95 is over this many seconds")
    ap.add_argument("--external", action="store_true", help="use a server already running on --port")
    args = ap.parse_args()
    sys.exit(asyncio.run(main_async(args)))


if __name__ == "__main__":
    main()
