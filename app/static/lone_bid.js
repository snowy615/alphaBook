/* Lone Bid — table client.
 *
 * Two pages share this file: the rules page (create/join) and the table.
 * The table polls once a second; the server closes a phase whose time is up
 * on read, so the clock keeps going even if a browser goes away.
 */
(function () {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  async function api(url, body) {
    const opts = { credentials: "include" };
    if (body !== undefined) {
      opts.method = "POST";
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(url, opts);
    const txt = await r.text();
    let data = {};
    try { data = txt ? JSON.parse(txt) : {}; } catch { /* not JSON */ }
    if (!r.ok) {
      const e = new Error(data.detail || `HTTP ${r.status}`);
      e.status = r.status;
      throw e;
    }
    return data;
  }

  function flash(text, bad) {
    const box = $("#msg");
    if (!box) return;
    box.textContent = text;
    box.className = "msp-msg msp-msg-" + (bad ? "error" : "ok");
    box.classList.remove("hidden");
    clearTimeout(flash.t);
    flash.t = setTimeout(() => box.classList.add("hidden"), 4200);
  }

  const CARDS = [1, 2, 3, 4, 5, 6, 7, 8];
  const LEVEL_HINT = {
    noob: "plays at random",
    normal: "sensible, a little noisy",
    good: "always takes the best odds",
    cracked: "assumes you're thinking too",
  };

  // ── Rules page ────────────────────────────────────────────────────────
  function initRulesPage() {
    $("#createBtn")?.addEventListener("click", async (e) => {
      e.target.disabled = true;
      try {
        const res = await api("/lone-bid/create", { seats: Number($("#seats")?.value || 4) });
        window.location.href = `/lone-bid/game/${res.game_id}`;
      } catch (err) {
        flash(err.status === 401 ? "Please log in first." : err.message, true);
        e.target.disabled = false;
      }
    });
    const join = async () => {
      const code = ($("#joinCode")?.value || "").trim().toUpperCase();
      if (code.length !== 6) { flash("Join codes are six characters.", true); return; }
      try {
        const res = await api("/lone-bid/join", { join_code: code });
        window.location.href = `/lone-bid/game/${res.game_id}`;
      } catch (err) {
        flash(err.status === 401 ? "Please log in first." : err.message, true);
      }
    };
    $("#joinBtn")?.addEventListener("click", join);
    $("#joinCode")?.addEventListener("keydown", (e) => { if (e.key === "Enter") join(); });
  }

  // ── Table ─────────────────────────────────────────────────────────────
  function initTable(gameId) {
    let state = null;
    let picked = [];           // cards chosen to reveal, before sending
    let pickKey = "";          // round+turn+phase the picks belong to
    let busy = false;
    let botLevel = "normal";

    // One request at a time: the next poll is scheduled only once the last
    // one has answered, so a slow server never gets a pile of them. A
    // background tab, or a server that's struggling, is asked less often.
    let polling = false;
    let failures = 0;
    async function poll() {
      if (busy || polling) return;
      polling = true;
      try {
        state = await api(`/lone-bid/game/${gameId}/state`);
        failures = 0;
        render();
      } catch (err) {
        if (err.status === 401) window.location.href = "/login";
        failures += 1;
      }
      polling = false;
    }
    function pollDelay() {
      if (failures) return Math.min(10000, 1000 * 2 ** failures);
      if (state && state.status === "finished") return 15000;
      if (document.hidden) return 5000;
      return state && state.status === "lobby" ? 2000 : 1000;
    }
    async function pollLoop() {
      await poll();
      setTimeout(pollLoop, pollDelay());
    }

    async function send(path, body) {
      if (busy) return;           // a second click while the first is on its way
      busy = true;
      let fresh = false;
      try {
        const res = await api(`/lone-bid/game/${gameId}/${path}`, body);
        if (res && res.players) state = res; else fresh = true;   // start returns no table
        picked = [];
      } catch (err) {
        flash(err.message, true);
      }
      busy = false;
      if (fresh) await poll(); else render();
    }

    const name = (p) => `${esc(p.username)}${p.is_me ? ' <span class="lbd-you">you</span>' : ""}`;

    // A hand as eight little cards: gone ones dim, the locked one outlined.
    function handStrip(p) {
      return `<span class="lbd-strip">${CARDS.map((c) => {
        const gone = !p.hand.includes(c);
        const locked = p.locked === c && !gone;
        return `<span class="lbd-mini${gone ? " is-gone" : ""}${locked ? " is-locked" : ""}"
          title="${gone ? `${c} played` : locked ? `${c} locked ${state.phase === "result" ? "next" : "this"} turn` : `${c} in hand`}">${c}</span>`;
      }).join("")}</span>`;
    }

    function badge(p) {
      if (p.ready === true) return '<span class="lbd-badge lbd-b-ready">ready</span>';
      if (p.ready === false) return '<span class="lbd-badge lbd-b-wait">choosing</span>';
      return "";
    }

    function pairCell(p) {
      const r = state.result;
      if (!p.revealed && state.phase === "reveal" && p.locked != null) {
        return `<span class="lbd-card-sm is-locked" title="${esc(p.username)} can't show ${p.locked} this turn">${p.locked}</span>
          <span class="msp-muted lbd-locked-note">locked</span>`;
      }
      if (!p.revealed) return '<span class="msp-muted">—</span>';
      return p.revealed.map((c) => {
        const played = p.played === c && (state.phase === "result" || state.phase === "done" || p.is_me);
        const cancelled = played && r && r.cancelled.includes(c);
        const won = played && r && r.winner_id === p.user_id;
        return `<span class="lbd-card-sm${played ? " is-played" : ""}${cancelled ? " is-cancelled" : ""}${won ? " is-won" : ""}">${c}</span>`;
      }).join("");
    }

    function tableRows() {
      const rows = state.players.slice().sort((a, b) => b.score - a.score);
      return rows.map((p) => `
        <tr class="${p.is_me ? "is-me" : ""}${state.result && state.result.winner_id === p.user_id ? " is-winner" : ""}">
          <td class="lbd-name">${name(p)} ${badge(p)}</td>
          <td class="lbd-num">${p.score}</td>
          <td class="lbd-pair">${pairCell(p)}</td>
        </tr>`).join("");
    }

    function header() {
      const steps = [["reveal", "Reveal two"], ["play", "Play one"], ["result", "Result"]];
      const left = state.seconds_left, total = state.phase_total || 1;
      const pct = Math.max(0, Math.min(100, (left / total) * 100));
      const urgent = state.phase !== "result" && left <= 10;
      const lastRound = state.round >= state.rounds;
      const cp = `A round ends when all 8 cards are played. ${lastRound ? "Last round: most points at the end wins." : `Most points after round ${state.rounds} wins.`}`;
      const best = Math.max(0, ...state.players.map((p) => p.score));
      const leaders = state.players.filter((p) => p.score === best);
      const leader = best > 0 ? ` Leading: <strong>${leaders.map((p) => esc(p.username)).join(", ")}</strong> on ${best}.` : "";
      return `<div class="lbd-head card">
        <div class="lbd-head-main">
          <div class="lbd-round">Round ${state.round} <span>of ${state.rounds}</span> · Turn ${state.turn} <span>of ${state.turns} · ${state.seats} seats</span></div>
          <div class="lbd-cp${lastRound ? " is-hot" : ""}">${cp}${leader}</div>
          <ol class="lbd-steps">${steps.map(([k, label], i) =>
            `<li class="${state.phase === k ? "is-on" : ""}">${i + 1} · ${label}</li>`).join("")}</ol>
        </div>
        <div class="lbd-clock${urgent ? " is-urgent" : ""}"><div class="lbd-secs">${left}<span>s</span></div>
          <div class="lbd-bar"><span style="width:${pct}%"></span></div></div>
      </div>`;
    }

    function resultPanel() {
      const r = state.result;
      if (!r) return "";
      const head = r.winner
        ? `<strong>${esc(r.winner)}</strong> wins turn ${r.turn} with a lone <strong>${r.value}</strong> (+${r.value} points).`
        : `Turn ${r.turn}: every number was matched, so nobody wins.`;
      const extra = [];
      if (r.cancelled.length) extra.push(`Cancelled: ${r.cancelled.join(", ")}.`);
      let banner = "";
      if (r.round_over && !r.final) {
        banner = `<div class="lbd-banner">Round ${r.round} is over: every card has been played. Everyone gets 1 to 8 back for round ${r.round + 1}.</div>`;
      }
      if (r.final && r.final.length) {
        const top = r.final.filter((f) => f.place === 1);
        banner = `<div class="lbd-banner">Game over: <strong>${top.map((f) => esc(f.username)).join(" and ")}</strong>
          ${top.length > 1 ? "share the win" : "wins"} with ${top[0].score} point${top[0].score === 1 ? "" : "s"}.</div>`;
      }
      const me = state.players.find((p) => p.is_me);
      let mine = "";
      if (me && me.played) {
        if (r.winner_id === me.user_id) mine = `Your ${me.played} won the turn.`;
        else if (r.cancelled.includes(me.played)) mine = `Your ${me.played} was matched, so it cancelled out.`;
        else if (r.value) mine = `Your ${me.played} stood alone, but ${r.value} was lower.`;
      }
      const next = r.final ? "See the ranking" : r.round_over ? `Start round ${r.round + 1}` : "Next turn";
      const skip = state.is_host && state.phase === "result"
        ? `<div class="lbd-next"><button class="btn primary" id="nextBtn" type="button" data-round="${state.round}" data-turn="${state.turn}">${next}</button>
            <span class="msp-muted">You're the host. Otherwise it moves on when the clock runs out.</span></div>`
        : "";
      return `<div class="lbd-result">${head} <span class="msp-muted">${extra.join(" ")}</span>
        ${mine ? `<div class="lbd-mine">${mine}</div>` : ""}${banner}${skip}</div>`;
    }

    function previousLine() {
      const r = state.previous;
      if (!r) return "";
      const what = r.winner ? `${esc(r.winner)} won with a lone ${r.value}` : "nobody won (every number was matched)";
      return `<div class="lbd-prev">Last turn: ${what}${r.cancelled.length ? `; ${r.cancelled.join(", ")} cancelled` : ""}.</div>`;
    }

    function myCards() {
      const me = state.players.find((p) => p.is_me);
      if (!me || me.status !== "active" || !me.hand) return "";
      return `<div class="lbd-mycards"><span class="msp-muted">Your cards</span> ${handStrip(me)}
        <span class="msp-muted lbd-mycards-note">Only you can see these.</span></div>`;
    }

    function actionPanel() {
      return actionCore() + (state.phase === "reveal" ? "" : myCards());
    }

    function actionCore() {
      const my = state.my;
      if (!my) return '<div class="lbd-action msp-muted">You\'re watching this table.</div>';
      if (state.phase === "result") return "";
      if (my.status !== "active") return '<div class="lbd-action msp-muted">You\'re watching this table.</div>';
      const key = `${state.round}-${state.turn}-${state.phase}`;
      if (key !== pickKey) {
        pickKey = key;
        picked = my.available.length === 2 ? my.available.slice() : [];   // no choice to make
      }
      const waiting = state.players.filter((p) => p.status === "active" && p.ready === false && !p.is_me).length;

      if (state.phase === "reveal") {
        if (my.revealed) {
          const cards = my.revealed.map((c) => `<span class="lbd-card-sm">${c}</span>`).join(" ");
          const forced = my.available.length <= 2 ? " (the only cards you could show)" : "";
          return `<div class="lbd-action">You revealed ${cards}${forced}. Waiting for ${waiting} more…</div>`;
        }
        return `<div class="lbd-action">
          <div class="lbd-prompt">${my.available.length === 2
            ? `Only ${my.available[0]} and ${my.available[1]} can be shown this turn, so they're picked for you.`
            : "Pick two cards to show the table. You'll play one of them."}</div>
          <div class="lbd-hand">${CARDS.map((c) => {
            const has = my.hand.includes(c), locked = my.locked === c && has, ok = my.available.includes(c);
            return `<button type="button" class="lbd-card${picked.includes(c) ? " is-picked" : ""}${locked ? " is-locked" : ""}${!has ? " is-gone" : ""}"
              data-card="${c}" ${ok ? "" : "disabled"} title="${!has ? "Played this round" : locked ? "Locked this turn" : ""}">${c}${locked ? '<span class="lbd-lock">locked</span>' : ""}</button>`;
          }).join("")}</div>
          <button class="btn primary" id="revealBtn" ${picked.length === 2 ? "" : "disabled"}>${picked.length === 2 ? `Reveal ${picked.slice().sort((a, b) => a - b).join(" and ")}` : "Pick two"}</button>
        </div>`;
      }
      if (state.phase === "play") {
        if (my.played) {
          return `<div class="lbd-action">You played <span class="lbd-card-sm is-played">${my.played}</span>. Waiting for ${waiting} more…</div>`;
        }
        return `<div class="lbd-action">
          <div class="lbd-prompt">Play one of your two. The other is locked next turn.</div>
          <div class="lbd-hand">${(my.revealed || []).map((c) => {
            return `<button type="button" class="lbd-card lbd-card-play" data-play="${c}">${c}
              <span class="lbd-play-label">Play ${c}</span></button>`;
          }).join("")}</div>
        </div>`;
      }
      return "";
    }

    function lobby() {
      const empty = state.seats - state.players.length;
      return `<div class="lbd-lobby">
        <div class="card msp-panel"><div class="head"><h3>Table</h3><span class="msp-muted">${state.players.length} of ${state.seats} seated</span></div>
          <div class="msp-panel-body">
            <div class="lbd-code-row"><span class="msp-muted">Join code</span><strong class="lbd-code">${esc(state.join_code)}</strong>
              <button class="btn ghost" id="copyCode" type="button">Copy</button></div>
            <p class="msp-muted" style="margin:0 0 8px;">Friends join at alphabook.uk/lone-bid with this code.</p>
            <ul class="lbd-seats">${state.players.map((p) => `<li>${name(p)}</li>`).join("")}
              ${Array.from({ length: empty }, () => '<li class="msp-muted">empty seat: a bot takes it</li>').join("")}</ul>
          </div></div>
        <div class="card msp-panel"><div class="head"><h3>${state.is_host ? "Start" : "Waiting for the host"}</h3></div>
          <div class="msp-panel-body">
          ${state.is_host ? `
            <label class="msp-label" for="seatCount">Seats</label>
            <select id="seatCount" class="msp-input">${Array.from({ length: state.max_seats - state.min_seats + 1 }, (_, i) => state.min_seats + i)
              .map((n) => `<option value="${n}"${n === state.seats ? " selected" : ""}${n < state.players.length ? " disabled" : ""}>${n} seats</option>`).join("")}</select>
            <p class="msp-muted lbd-plan">${state.rounds} rounds of ${state.turns} turns. Most points wins.</p>
            <label class="msp-label" for="botLevel" style="margin-top:10px;">Bots for the empty seats</label>
            <select id="botLevel" class="msp-input">${state.bot_levels.map((l) => `<option value="${l}"${l === botLevel ? " selected" : ""}>${l}: ${LEVEL_HINT[l]}</option>`).join("")}</select>
            <button class="btn primary" id="startBtn" style="margin-top:10px;">${empty ? `Start with ${empty} bot${empty === 1 ? "" : "s"}` : "Start"}</button>
            <p class="msp-muted">Share the code first if you want friends at the table. Once it starts, nobody else can join.</p>`
          : `<p class="msp-muted">${esc(state.host_name)} will start the game. Empty seats are filled with bots.</p>
             ${state.joined ? '<button class="btn ghost" id="leaveBtn">Give up my seat</button>' : ""}`}
          </div></div>
        <div class="card msp-panel lbd-howto-wide">${howTo()}</div>
      </div>`;
    }

    function howTo() {
      return `<div class="head"><h3>How it works</h3></div><div class="msp-panel-body"><ol class="lbd-howto">
        <li>Each round, everyone starts with cards 1 to 8.</li>
        <li>Each turn, pick two cards to show. Everyone's pairs appear at once.</li>
        <li>Play one of your two. The other can't be shown next turn.</li>
        <li>Numbers played more than once cancel. The lowest number left scores its value in points.</li>
        <li>The round ends when all 8 cards are played.</li>
        <li>After ${state.rounds} rounds, the most points wins.</li>
      </ol></div>`;
    }

    function finished() {
      const rows = (state.results || []).map((r) => `
        <li class="lbd-rank${r.user_id === state.me ? " is-me" : ""}${r.place === 1 ? " is-first" : ""}">
          <span class="lbd-rank-n">${r.place}</span>
          <span class="lbd-rank-name">${esc(r.username)}${r.user_id === state.me ? ' <span class="lbd-you">you</span>' : ""}</span>
          <span class="lbd-rank-pts">${r.points} pt${r.points === 1 ? "" : "s"}</span>
        </li>`).join("");
      return `<div class="card msp-panel lbd-over"><div class="head"><h3>Game over</h3></div>
        <div class="msp-panel-body"><ol class="lbd-ranking">${rows}</ol>
          <div class="lbd-over-actions">
            <button class="btn primary" id="againBtn" type="button">Play again</button>
            <a class="btn ghost" href="/leaderboard">Leaderboard</a></div></div></div>`;
    }

    function sidePanel() {
      const hist = (state.history || []).filter((h) => h.round === state.round).reverse().map((h) =>
        `<li><span class="msp-muted">Turn ${h.turn || "–"}</span> ${h.winner ? `${esc(h.winner)} · ${h.value}` : '<span class="msp-muted">no winner</span>'}</li>`).join("");
      return `<div class="card msp-panel"><div class="head"><h3>Round ${state.round}</h3></div>
        <div class="msp-panel-body"><ul class="lbd-hist">${hist || '<li class="msp-muted">No turns yet.</li>'}</ul></div></div>
        <div class="card msp-panel">${howTo()}</div>`;
    }

    // Only redraw what changed: the clock ticks every second, but rebuilding
    // the cards or an open dropdown under someone's mouse would lose clicks.
    const drawn = {};
    function put(id, html, after) {
      const el = document.getElementById(id);
      if (!el || drawn[id] === html) return;
      drawn[id] = html;
      el.innerHTML = html;
      if (after) after();
    }

    function render() {
      const area = $("#gameArea");
      if (!state || !area) return;
      const mode = state.status === "playing" ? "table" : state.status;
      if (area.dataset.mode !== mode) {
        area.dataset.mode = mode;
        Object.keys(drawn).forEach((k) => delete drawn[k]);
        area.innerHTML = mode === "table"
          ? `<div id="lbdHead"></div><div class="lbd-board"><div class="lbd-main" id="lbdMain"></div>
               <div class="lbd-side" id="lbdSide"></div></div>`
          : '<div id="lbdWhole"></div>';
      }
      if (mode === "lobby") { put("lbdWhole", lobby()); return; }
      if (mode === "finished") {
        put("lbdWhole", finished());
        return;
      }
      put("lbdHead", header());
      put("lbdMain", `${resultPanel()}${previousLine()}${actionPanel()}
        <div class="card lbd-scroll"><table class="msp-table lbd-table">
          <thead><tr><th>Player</th>
            <th class="lbd-num" title="The card values you've won with. Most after round ${state.rounds} wins."><span class="lbd-long">Points</span><span class="lbd-short">Pts</span></th>
            <th class="lbd-pair">${state.phase === "reveal" ? "Pair" : "Pair · played"}</th></tr></thead>
          <tbody>${tableRows()}</tbody></table>
          <div class="lbd-key"><span><span class="lbd-card-sm is-won">2</span> won</span>
            <span><span class="lbd-card-sm is-cancelled">3</span> matched, cancelled</span>
            <span><span class="lbd-card-sm is-played">5</span> played</span>
            <span><span class="lbd-card-sm is-locked">4</span> locked: can't be shown this turn</span>
            <span><span class="lbd-mini is-gone">6</span> your used card</span></div></div>`);
      put("lbdSide", sidePanel());
    }

    document.addEventListener("click", (e) => {
      const card = e.target.closest("[data-card]");
      if (card && !card.disabled) {
        const c = Number(card.dataset.card);
        if (picked.includes(c)) picked = picked.filter((x) => x !== c);
        else if (picked.length < 2) picked.push(c);
        else picked = [picked[1], c];
        render();
        return;
      }
      const playBtn = e.target.closest("[data-play]");
      if (playBtn) { send("play", { card: Number(playBtn.dataset.play) }); return; }
      if (e.target.closest("#revealBtn") && picked.length === 2) { send("reveal", { cards: picked }); return; }
      if (e.target.closest("#startBtn")) { send("start", { bot_level: botLevel }); return; }
      const nextBtn = e.target.closest("#nextBtn");
      if (nextBtn) {
        nextBtn.disabled = true;
        send("next", { round: Number(nextBtn.dataset.round), turn: Number(nextBtn.dataset.turn) });
        return;
      }
      if (e.target.closest("#copyCode")) {
        navigator.clipboard.writeText(state.join_code).then(() => flash("Code copied."), () => flash(`The code is ${state.join_code}`));
        return;
      }
      if (e.target.closest("#againBtn")) {
        api("/lone-bid/create", {}).then((res) => { window.location.href = `/lone-bid/game/${res.game_id}`; },
                                         (err) => flash(err.message, true));
        return;
      }
      if (e.target.closest("#leaveBtn")) {
        api(`/lone-bid/game/${gameId}/leave`, {}).then(() => { window.location.href = "/lone-bid"; }, (err) => flash(err.message, true));
      }
    });
    document.addEventListener("change", (e) => {
      if (e.target.id === "botLevel") botLevel = e.target.value;
      if (e.target.id === "seatCount") {
        api(`/lone-bid/game/${gameId}/seats`, { seats: Number(e.target.value) }).then(poll, (err) => { flash(err.message, true); poll(); });
      }
    });

    pollLoop();
    document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  }

  (async () => {
    try {
      const me = await api("/me");
      const el = $("#userName");
      if (el) el.textContent = me.username || "user";
    } catch { /* the rules page reads fine signed out */ }
    if (window.GAME_ID) initTable(window.GAME_ID);
    else initRulesPage();
  })();
})();
