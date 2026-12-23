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

    const prices = {};
    const GAMES = window.MARKET_GAMES || [];
    const SYMS = window.SYMBOLS || [];

    const COMPANY = {
        AAPL: "Apple", MSFT: "Microsoft", NVDA: "NVIDIA", AMZN: "Amazon",
        GOOGL: "Alphabet", META: "Meta Platforms", TSLA: "Tesla",
    };

    // Prefer a real company name; fall back to the game's own name, but never
    // repeat the ticker back at the reader.
    function subtitleFor(game) {
        if (COMPANY[game.symbol]) return COMPANY[game.symbol];
        const cleaned = String(game.name || "").replace(/\s+Trading$/, "").trim();
        return cleaned && cleaned.toUpperCase() !== game.symbol.toUpperCase() ? cleaned : "";
    }

    // One plain row per market: name on the left, bid, ask and price on the
    // right. The whole row is a link into the trading screen.
    function buildStockCards() {
        const list = $("#stockGrid");
        if (!list) return;
        list.querySelectorAll(".mkt-row").forEach((r) => r.remove());

        GAMES.forEach(game => {
            const sym = game.symbol;
            const name = subtitleFor(game);
            const row = document.createElement("a");
            row.className = "mkt-row";
            row.href = `/trade/${encodeURIComponent(sym)}`;
            row.setAttribute("role", "listitem");
            row.dataset.q = `${sym} ${name}`.toLowerCase();
            row.innerHTML = `
              <span class="mkt-id">
                <span class="mkt-sym">${esc(sym)}</span>
                <span class="mkt-name">${esc(name)}</span>
              </span>
              <span class="mkt-num mkt-bid" id="bid-${esc(sym)}">—</span>
              <span class="mkt-num mkt-ask" id="ask-${esc(sym)}">—</span>
              <span class="mkt-num mkt-price" id="price-${esc(sym)}">—</span>`;
            list.appendChild(row);
        });
    }

    // Search: filters as you type; Enter opens the first match; "/" jumps here.
    function initSearch() {
        const box = $("#mktSearch");
        const none = $("#mktNone");
        if (!box) return;
        const rows = () => [...document.querySelectorAll(".mkt-row")];
        box.addEventListener("input", () => {
            const q = box.value.trim().toLowerCase();
            let shown = 0;
            rows().forEach((r) => {
                const hit = !q || r.dataset.q.includes(q);
                r.classList.toggle("hidden", !hit);
                if (hit) shown++;
            });
            none?.classList.toggle("hidden", shown > 0);
        });
        box.addEventListener("keydown", (e) => {
            if (e.key !== "Enter") return;
            const first = rows().find((r) => !r.classList.contains("hidden"));
            if (first) window.location.href = first.href;
        });
        document.addEventListener("keydown", (e) => {
            if (e.key === "/" && document.activeElement !== box && !/input|textarea/i.test(document.activeElement?.tagName || "")) {
                e.preventDefault();
                box.focus();
            }
        });
    }

    async function fetchPrice(sym) {
        try {
            const book = await fetchJSON(`/book/${sym}`);
            const bids = book.bids || [];
            const asks = book.asks || [];
            const bestBid = bids.length ? parseFloat(bids[0].px) : null;
            const bestAsk = asks.length ? parseFloat(asks[0].px) : null;

            const priceEl = $(`#price-${sym}`);
            const set = (id, txt) => { const e = $(id); if (e) e.textContent = txt; };

            if (bestBid == null || bestAsk == null) {
                if (priceEl) priceEl.textContent = "—";
                set(`#bid-${sym}`, "—");
                set(`#ask-${sym}`, "—");
                return false;
            }

            const mid = (bestBid + bestAsk) / 2;

            if (priceEl) {
                const prev = prices[sym];
                priceEl.textContent = money(mid);
                // Tick colour is the honest live signal here: it says the book
                // just moved, rather than inventing a daily percentage.
                priceEl.classList.remove("tick-up", "tick-down");
                if (prev != null && mid !== prev) {
                    priceEl.classList.add(mid > prev ? "tick-up" : "tick-down");
                }
                prices[sym] = mid;
            }

            set(`#bid-${sym}`, px2(bestBid));
            set(`#ask-${sym}`, px2(bestAsk));
            return true;
        } catch (e) {
            console.error(`Error fetching book for ${sym}:`, e);
            return false;
        }
    }

    async function updatePrices() {
        const results = await Promise.all(SYMS.map(fetchPrice));
        const live = results.filter(Boolean).length;
        const status = $("#marketStatus");
        const dot = $("#marketDot");
        if (status) {
            status.textContent = live
                ? `${live} market${live === 1 ? "" : "s"} live`
                : "waiting for quotes";
        }
        if (dot) dot.classList.toggle("is-live", live > 0);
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

    buildStockCards();
    initSearch();
    initAuthUI();
    updatePrices();
    pollEvery(updatePrices, 3000, { hiddenMs: 30000 });
})();
