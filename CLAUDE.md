# AlphaBook

FastAPI app on one Cloud Run instance (europe-west1, 1 vCPU, max-instances 1)
beside Firestore in eur3 (moved from us-central1 in December 2026; a database
round trip was about 0.1 s from there). Push to main deploys (GitHub Actions: CI + "Deploy to
Cloud Run + Firebase").

## Building or changing a multiplayer game

Read `docs/LIVE_GAMES.md` first and follow it. The short version:

- Tables live in a `live.LiveStore` named `store` (`app/live.py`).
- `GET .../state` polls read `await store.get(id)` from memory, use
  `current_user_for_polling`, and never touch `db_module.db`. Never change what
  `store.get` returns.
- Every change goes through `async with store.edit(id) as game:`.
- Pages poll with `pollEvery` from `static/poll.js`, never `setInterval`.
- Add the game to `loadtest/run.py` and run
  `venv/bin/python -m loadtest.run --players 300 --games <name>` before an event.

`tests/test_live_games.py` fails if a poll endpoint breaks these rules.

## One process serves everyone: never hold it up

Every request, from every game, runs on one event loop. Anything slow on a
request path stalls all of them, so:

- **No scans of a growing collection on a request.** P&L and trade counts come
  from the in-memory ledger (`app/ledger.py`): trades are read once at startup
  and added as they're saved (`ledger.record`). Whatever deletes trades calls
  `ledger.reset()`. Use `.select([...])` and `where` for anything else.
- **Sign-ins are remembered** for 30 s (`auth._user_cache`); market settings
  for 15 s (`main._market_for`). Every admin write clears both
  (`main.clear_short_caches`). Change an account's standing or a market
  anywhere else, and call it there too.
- **One database write per order**, queued per market in match order
  (`main._queue_save`). Don't add a second round trip to `submit_order`.
- **Independent reads go in `asyncio.gather`**, not one after another.
- **CPU-heavy work goes in `asyncio.to_thread`** (the leaderboard ranking, the
  review page render, PDFs), and background refreshes are started with
  `create_task`, not awaited (`scores.sync_market_sim_soon`).

Before an event, run the mixed test and check it passes:

```bash
venv/bin/python -m loadtest.run --players 300 --visitors 100 --trades 4000
```

## Checks before pushing

```bash
venv/bin/ruff check app/
venv/bin/python -m pytest -q
```
