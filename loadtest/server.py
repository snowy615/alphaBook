"""Runs the real app on the fake Firestore, for loadtest/run.py.

    venv/bin/python -m loadtest.server --port 8890 --latency 0.1 --users 400

The app is the production one (same routes, same single process and event
loop as Cloud Run); only the database is swapped for tests/fakefs.py, with
``--latency`` seconds per round trip (us-central1 to eur3 is about 0.1 s).
The market engines aren't started: games don't need them. Users u0..uN are
created as members so any of them can sign in with a token.
"""

import argparse
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SECRET_KEY", "loadtest-secret")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8890)
    ap.add_argument("--latency", type=float, default=0.1)
    ap.add_argument("--jitter", type=float, default=0.03)
    ap.add_argument("--users", type=int, default=400)
    ap.add_argument("--cpu", type=float, default=0.002, help="CPU seconds per round trip (real client decoding)")
    args = ap.parse_args()

    import uvicorn
    from app import db as db_module
    from app import main as app_main
    from tests.fakefs import FakeFirestore

    db = FakeFirestore(latency=args.latency, jitter=args.jitter, cpu=args.cpu)
    for i in range(args.users):
        db.put(f"users/u{i}", {"username": f"player{i}", "full_name": f"Player {i}", "email": f"p{i}@example.com",
                               "membership": "Quant Analyst", "balance": 10000.0, "is_admin": False,
                               "is_blacklisted": False, "role": "general"})
    db.put("users/admin0", {"username": "admin0", "full_name": "Load Test Admin", "email": "admin0@example.com",
                            "balance": 10000.0, "is_admin": True, "is_blacklisted": False, "role": "general"})
    db_module.db = db

    try:
        from app import live
    except ImportError:                 # an older checkout, from before app/live.py
        live = None

    @asynccontextmanager
    async def quiet_lifespan(_app):
        yield
        if live:
            await live.flush_all()

    app_main.app.router.lifespan_context = quiet_lifespan

    @app_main.app.get("/__loadtest/ops", include_in_schema=False)
    async def ops():
        return dict(db.ops)

    uvicorn.run(app_main.app, host="127.0.0.1", port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
