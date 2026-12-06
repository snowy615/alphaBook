# AlphaBook

FastAPI app on one Cloud Run instance (us-central1, 1 vCPU, max-instances 1)
with Firestore in eur3. Push to main deploys (GitHub Actions: CI + "Deploy to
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

## Checks before pushing

```bash
venv/bin/ruff check app/
venv/bin/python -m pytest -q
```
