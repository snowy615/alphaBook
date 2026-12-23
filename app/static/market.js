(function () {
    "use strict";

    const $ = (sel, root = document) => root.querySelector(sel);

    const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);

    // Two decimals, always. A mid of $299.575 printed at three decimals just
    // read as a rounding bug on the board.
    const money = (n) => {
        if (n == null || !isFinite(n)) return "—";
        return "$" + Number(n).toLocaleString(undefined, {
            minimumFractionDigits: 2, maximumFractionDigits: 2,
        });
    };
    const px2 = (n) => (n == null || !isFinite(n) ? "—" : Number(n).toFixed(2));

    const fetchJSON = async (url, init) => {
        const r = await fetch(url, { credentials: "include", ...init });
        if (!r.ok) throw new Error(String(r.status));
        const txt = await r.text();
        try { return JSON.parse(txt); } catch { return {}; }
    };

    const GAMES = window.MARKET_GAMES || [];
    const SYMS = GAMES.map((g) => g.symbol);
    const COMPANY = {
        AAPL: "Apple", MSFT: "Microsoft", NVDA: "NVIDIA", AMZN: "Amazon",
        GOOGL: "Alphabet", META: "Meta Platforms", TSLA: "Tesla",
    };
    const HISTORY_MAX = 240;
    const state = {};      // symbol -> { price, prev, base, history: [] }
    const seenTrades = new Set();

    // Prefer a real company name; fall back to the game's own name, but never
    // repeat the ticker back at the reader.
    function subtitleFor(game) {
        if (COMPANY[game.symbol]) return COMPANY[game.symbol];
        const cleaned = String(game.name || "").replace(/\s+Trading$/, "").trim();
        return cleaned && cleaned.toUpperCase() !== game.symbol.toUpperCase() ? cleaned : "";
    }

    const pct = (p, base) => (base ? ((p - base) / base) * 100 : 0);
    const fmtPct = (v) => `${v >= 0 ? "+" : "−"}${Math.abs(v).toFixed(2)}%`;

    // ── Cards ────────────────────────────────────────────────────────────────
    function buildCards() {
        const grid = $("#stockGrid");
        if (!grid) return;
        grid.innerHTML = GAMES.map((game) => {
            const sym = esc(game.symbol);
            const name = subtitleFor(game);
            return `
            <a class="mkt-card" href="/trade/${encodeURIComponent(game.symbol)}" data-sym="${sym}"
               data-q="${esc(`${game.symbol} ${name}`.toLowerCase())}">
              <div class="mkt-card-top">
                <div class="mkt-card-id"><span class="mkt-sym">${sym}</span><span class="mkt-name">${esc(name)}</span></div>
                <span class="mkt-chg" data-el="chg">—</span>
              </div>
              <div class="mkt-card-price" data-el="price">—</div>
              <svg class="mkt-spark" viewBox="0 0 300 70" preserveAspectRatio="none" data-el="spark">
                <defs><linearGradient id="g-${sym}" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0" stop-color="currentColor" stop-opacity=".28"/>
                  <stop offset="1" stop-color="currentColor" stop-opacity="0"/></linearGradient></defs>
                <path class="mkt-spark-area" fill="url(#g-${sym})" d=""/>
                <path class="mkt-spark-line" fill="none" d=""/>
                <circle class="mkt-spark-dot" r="3" cx="-10" cy="-10"/>
              </svg>
              <div class="mkt-card-foot">
                <span class="mkt-quote">Bid <b data-el="bid">—</b></span>
                <span class="mkt-quote">Ask <b data-el="ask">—</b></span>
                <span class="mkt-go">Trade →</span>
              </div>
            </a>`;
        }).join("");
    }

    function sparkPaths(points) {
        if (points.length < 2) return null;
        const lo = Math.min(...points), hi = Math.max(...points);
        const span = hi - lo || hi * 0.0005 || 1;
        const n = points.length - 1;
        const xy = points.map((p, i) => [(i / n) * 300, 64 - ((p - lo) / span) * 58]);
        const line = xy.map(([x, y], i) => `${i ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
        return { line, area: `${line} L300,70 L0,70 Z`, last: xy[xy.length - 1] };
    }

    function paint(sym) {
        const card = document.querySelector(`.mkt-card[data-sym="${CSS.escape(sym)}"]`);
        const st = state[sym];
        if (!card || !st || st.price == null) return;
        const el = (k) => card.querySelector(`[data-el="${k}"]`);
        const change = pct(st.price, st.base);
        const up = change >= 0;
        card.classList.toggle("is-up", up);
        card.classList.toggle("is-down", !up);

        const priceEl = el("price");
        priceEl.textContent = money(st.price);
        if (st.prev != null && st.price !== st.prev) {
            priceEl.classList.remove("flash-up", "flash-down");
            void priceEl.offsetWidth;                       // restart the animation
            priceEl.classList.add(st.price > st.prev ? "flash-up" : "flash-down");
        }
        const chg = el("chg");
        chg.textContent = fmtPct(change);
        chg.title = st.baseIsClose ? "Change since the previous close" : "Change since you opened this page";
        el("bid").textContent = px2(st.bid);
        el("ask").textContent = px2(st.ask);

        const paths = sparkPaths(st.history);
        if (paths) {
            const svg = el("spark");
            svg.querySelector(".mkt-spark-line").setAttribute("d", paths.line);
            svg.querySelector(".mkt-spark-area").setAttribute("d", paths.area);
            const dot = svg.querySelector(".mkt-spark-dot");
            dot.setAttribute("cx", paths.last[0]);
            dot.setAttribute("cy", paths.last[1]);
        }
    }

    // ── Ticker tape: every market, scrolling, twice over for a seamless loop ─
    function paintTape() {
        const tape = $("#mktTape");
        if (!tape) return;
        const items = SYMS.filter((s) => state[s] && state[s].price != null).map((s) => {
            const c = pct(state[s].price, state[s].base);
            return `<span class="mkt-tape-item"><b>${esc(s)}</b> ${px2(state[s].price)}
                    <span class="${c >= 0 ? "up" : "down"}">${c >= 0 ? "▲" : "▼"} ${Math.abs(c).toFixed(2)}%</span></span>`;
        }).join("");
        if (items) tape.innerHTML = items + items;
    }

    // ── Live trades feed ─────────────────────────────────────────────────────
    function paintTrades(trades) {
        const list = $("#mktFeed");
        if (!list) return;
        const fresh = [];
        trades.slice().reverse().forEach((t) => {
            const key = `${t.symbol}-${t.ts}-${t.price}-${t.qty}`;
            if (seenTrades.has(key)) return;
            seenTrades.add(key);
            fresh.push(t);
        });
        if (!fresh.length) return;
        list.querySelector(".mkt-feed-empty")?.remove();
        const firstLoad = !list.children.length;
        fresh.forEach((t) => {
            const buy = t.side !== "SELL";
            const li = document.createElement("li");
            li.className = `mkt-trade ${buy ? "buy" : "sell"}${firstLoad ? "" : " is-new"}`;
            const when = new Date(t.ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
            li.innerHTML = `<span class="mkt-trade-side">${buy ? "Buy" : "Sell"}</span>
                <a href="/trade/${encodeURIComponent(t.symbol)}" class="mkt-trade-sym">${esc(t.symbol)}</a>
                <span class="mkt-trade-qty">${Number(t.qty)} @ ${px2(t.price)}</span>
                <time>${esc(when)}</time>`;
            list.prepend(li);
        });
        while (list.children.length > 12) list.lastElementChild.remove();
    }

    // ── Polling ──────────────────────────────────────────────────────────────
    let loaded = false;
    async function update() {
        if (!SYMS.length) return false;
        const data = await fetchJSON(`/api/market/live?symbols=${encodeURIComponent(SYMS.join(","))}${loaded ? "" : "&history=1"}`);
        const markets = data.markets || {};
        let live = 0;
        SYMS.forEach((sym) => {
            const m = markets[sym];
            if (!m || m.price == null) return;
            live++;
            const st = state[sym] || (state[sym] = { history: [] });
            if (!loaded && Array.isArray(m.history)) st.history = m.history.slice(-HISTORY_MAX);
            st.prev = st.price;
            st.price = m.price;
            st.bid = m.bid;
            st.ask = m.ask;
            st.baseIsClose = !!m.prev_close;
            st.base = m.prev_close || st.base || st.history[0] || m.price;
            st.history.push(m.price);
            if (st.history.length > HISTORY_MAX) st.history.shift();
            paint(sym);
        });
        loaded = true;
        paintTape();
        paintTrades(data.trades || []);
        const status = $("#marketStatus");
        if (status) status.textContent = live ? `${live} market${live === 1 ? "" : "s"} live` : "waiting for quotes";
        $("#marketDot")?.classList.toggle("is-live", live > 0);
        return true;
    }

    // ── Search ───────────────────────────────────────────────────────────────
    function initSearch() {
        const box = $("#mktSearch");
        const none = $("#mktNone");
        if (!box) return;
        const cards = () => [...document.querySelectorAll(".mkt-card")];
        box.addEventListener("input", () => {
            const q = box.value.trim().toLowerCase();
            let shown = 0;
            cards().forEach((c) => {
                const hit = !q || c.dataset.q.includes(q);
                c.classList.toggle("hidden", !hit);
                if (hit) shown++;
            });
            none?.classList.toggle("hidden", shown > 0);
        });
        box.addEventListener("keydown", (e) => {
            if (e.key !== "Enter") return;
            const first = cards().find((c) => !c.classList.contains("hidden"));
            if (first) window.location.href = first.href;
        });
        document.addEventListener("keydown", (e) => {
            if (e.key === "/" && document.activeElement !== box && !/input|textarea/i.test(document.activeElement?.tagName || "")) {
                e.preventDefault();
                box.focus();
            }
        });
    }

    // Auth UI
    async function initAuthUI() {
        const loginBox = $("#loginBox");
        const userBox = $("#userBox");
        const userNameEl = $("#userName");
        const adminLink = $("#adminLink");

        function showGuest() {
            loginBox?.classList.remove("hidden");
            userBox?.classList.add("hidden");
            if (adminLink) adminLink.style.display = "none";
        }

        function showUser(nameLike, isAdmin) {
            if (userNameEl) userNameEl.textContent = String(nameLike || "user");
            loginBox?.classList.add("hidden");
            userBox?.classList.remove("hidden");
            if (adminLink) adminLink.style.display = isAdmin ? "inline-block" : "none";
        }

        try {
            const me = await fetchJSON("/me");
            showUser(me?.username || me?.name || me?.email || me?.id || "user", me?.is_admin || false);
        } catch {
            showGuest();
        }
    }

    buildCards();
    initSearch();
    initAuthUI();
    update().catch(() => {});
    pollEvery(update, 2000, { hiddenMs: 30000 });
})();
