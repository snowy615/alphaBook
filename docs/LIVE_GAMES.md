# Live games: how to build one that survives a full room

AlphaBook runs as **one Python process on one Cloud Run instance** (1 vCPU). It
has to: the order book and every live game table are kept in that process's
memory. The database, Firestore, is in Europe and the app is in the US, so
every read or write is about **0.1 s away**, and decoding a document costs
**2–6 ms of the one CPU**.

Every player's page asks for the table's state about once a second. Fifty
people at the same moment is fifty requests a second; an event with a few
hundred is several hundred. In November 2026, fifty people playing Lone Bid
took the site down: each poll queued behind a lock waiting on Firestore,
browsers fired more polls while waiting, and Cloud Run started refusing
everything (HTTP 429).

Everything below exists so that can't happen again. Follow it for every game.

## The rules

1. **Keep tables in a `LiveStore`** (`app/live.py`), named `store`, one per game:

   ```python
   from app import live
   store = live.LiveStore("my_game_games", missing="Table not found")
   ```

2. **The poll endpoint is `GET .../state`, reads from memory, and uses
   `current_user_for_polling`:**

   ```python
   @router.get("/game/{game_id}/state")
   async def state(game_id: str, user: User = Depends(current_user_for_polling)):
       game = await store.get(game_id)          # memory: no lock, no database
       if due(game):                            # a timer ran out? (cheap check)
           async with store.edit(game_id) as game:
               advance(game)
       return view(game, user)                  # build a new dict; never change `game`
   ```

   - Never `await db_module.db...` in a poll. A test fails if you do.
   - `due(game)` is a cheap yes/no ("is a deadline past?"). Only then take the
     lock. Most polls must find nothing due.
   - What `store.get` returns is **shared with every other request**. Don't
     change it, sort it in place or append to it. Build the response from it.

3. **Every change goes through `store.edit`:**

   ```python
   @router.post("/game/{game_id}/move")
   async def move(game_id: str, req: MoveRequest, user: User = Depends(current_user)):
       async with store.edit(game_id) as game:
           if game["status"] != "playing":
               raise HTTPException(400, "Not running")   # raising saves nothing
           game["moves"].append(...)                     # saved when the block ends
       return {"ok": True}
   ```

   - Changes to one table happen one at a time, so two players acting at
     once can't overwrite each other. (Before this, Mental Math lost answers
     and Poker Auction gave two teams the same id when people acted together.)
   - The block works on a copy. Raise and nothing changes.
   - Firestore is written **in the background**: requests don't wait for it,
     back-to-back changes are merged into one write, and failures are retried.
     `store.edit(game_id, durable=True)` waits for the write when it matters.
   - Keep slow work out of the block where you can: the lock is held while
     it runs, and every move on that table waits for it.

4. **Create with `store.create`, find join codes with `store.find`:**

   ```python
   game_id = await store.create(game)                       # written at once
   game_id = await store.find("join_code", code, status="lobby")
   async with store.edit(game_id) as game: ...              # then join through edit
   ```

5. **Keep everything a poll needs inside the table document.** No queries
   per poll (Fives used to query every answer on every poll). If you also want
   rows elsewhere for history, write them outside the lock.

6. **Work results out once, when the game ends,** and store them in the
   table. Don't recompute (and re-randomise) them on every poll.

7. **Nothing outside the game may write its documents directly.** Admin tools
   go through `live.store_for(collection)` (see `app/admin.py`), or the copy in
   memory would overwrite them.

8. **Pages poll with `pollEvery`** (`static/poll.js`), never `setInterval`:

   ```html
   <script src="/static/poll.js?v=1"></script>
   ```
   ```js
   pollEvery(async () => {
     try { render(await api(`/my-game/game/${id}/state`)); }
     catch (err) { if (err.status === 404) stop(); return false; }   // false = back off
   }, 1000);
   ```

   One request at a time, slower in a background tab, backs off on errors.
   Never stop polling for good on a 503: that's the server asking you to wait.

## What protects the server even if a game gets this wrong

- **Load shedding** (`app/overload.py`): when the event loop falls behind
  (more than 0.3 s) or too many requests are in progress, polls get an instant
  `503 Retry-After: 2` and pages back off; moves and page loads still go
  through. `GET /admin/load` shows the live numbers during an event: requests
  per second, p95 latency, loop lag, polls shed, unsaved tables.
- **Cloud Run concurrency 800** (`.github/workflows/deploy.yml`), above the
  app's own limits, so Cloud Run doesn't refuse requests before the app can
  shed them.
- **Flush on shutdown**: a deploy or scale-down writes every pending change
  first.

## Check it before you host an event

```bash
venv/bin/python -m loadtest.run --players 300 --seconds 60
venv/bin/python -m loadtest.run --players 300 --games my_game
```

This runs the real app against a fake Firestore with the real latency and
decoding cost, with simulated players polling and moving like browsers do. It
prints latency per endpoint, errors, Firestore traffic and CPU, and ends with
PASS or FAIL. Add your game to `GAMES` in `loadtest/run.py`.

Measured in December 2026 on a laptop (Cloud Run's vCPU is roughly half as
fast):

| | 400 players | 1,000 players |
|---|---|---|
| Before (direct Firestore per poll) | CPU 72%, poll p95 0.48 s | collapsed: p95 3.6 s, connections failing |
| After (LiveStore) | CPU 32%, poll p95 0.12 s | CPU 69%, poll p95 0.13 s, no errors |

## Tests that hold the line

- `tests/test_live.py`: the store (polls read once, refused changes don't save,
  simultaneous changes are all kept, writes merge and retry, flush).
- `tests/test_live_games.py`: every game end to end, plus a guard that fails
  if any `GET .../state` endpoint isn't served from a `LiveStore` with
  `current_user_for_polling`.
