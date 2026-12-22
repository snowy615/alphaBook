/* An archived cycle (admins only): applications and Bootcamp judging, read-only. */
(function () {
  "use strict";
  const KEY = window.ARCHIVE_KEY;
  const $ = (s) => document.querySelector(s);
  const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (v, d = 2) => (v == null || v === "" ? "—" : Number.isInteger(v) ? String(v) : Number(v).toFixed(d).replace(/\.?0+$/, ""));
  const day = (iso) => (iso ? new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" }) : "");
  const nameOf = (r) => r.full_name || r.username || r.user_id;
  let data = null;
  let open = new Set();
  let query = "";

  // ── Applications ───────────────────────────────────────────────────────
  function appDetail(r) {
    const rv = r.review;
    const reviews = rv.entries.length ? rv.entries.map((e) => `<div class="ar-review">
        <strong>${esc(e.reviewer_name)}</strong>
        <span class="ar-muted"> · CV ${e.cv_score == null ? "—" : `${e.cv_score}/${e.cv_max || rv.cv_max}`}
          · interview ${e.interview_score == null ? "—" : `${e.interview_score}/${e.interview_max || rv.interview_max}`}
          ${e.updated_at ? ` · ${esc(day(e.updated_at))}` : ""}</span>
        ${e.note ? `<p class="ar-text">${esc(e.note)}</p>` : ""}</div>`).join("") : '<p class="ar-muted">No reviews.</p>';
    const iv = r.interview;
    return `<tr class="ar-detail"><td colspan="9">
      <h4>Decision</h4>
      <p class="ar-text"><span class="ar-pill ${esc(r.status)}">${esc(r.status)}</span>
        ${r.decided_by ? ` by ${esc(r.decided_by)}` : ""}${r.decided_at ? ` on ${esc(day(r.decided_at))}` : ""}
        ${r.offer_response ? ` · offer ${esc(r.offer_response)}` : ""}${r.is_fast_tracked ? " · fast-tracked" : ""}</p>
      ${r.decision_note ? `<p class="ar-text">${esc(r.decision_note)}</p>` : ""}
      <h4>Reviews (${rv.count})</h4>${reviews}
      ${iv ? `<h4>Interview</h4><p class="ar-text">${esc(iv.status || "")}${iv.when ? ` · ${esc(day(iv.when))}` : ""}${iv.interviewer_name ? ` · ${esc(iv.interviewer_name)}` : ""}</p>` : ""}
      <h4>Applicant</h4>
      <p class="ar-text">${esc([r.oxford_email || r.email, r.college, r.degree, r.year_of_study].filter(Boolean).join(" · "))}
        ${r.cv_uploaded ? ` · <a href="/apply/admin/${encodeURIComponent(r.user_id)}/cv" target="_blank" rel="noopener">CV</a>` : ""}</p>
      ${r.motivation_text ? `<h4>Behavioural answer</h4><p class="ar-text">${esc(r.motivation_text)}</p>` : ""}
      ${r.estimation_text ? `<h4>Estimation answer</h4><p class="ar-text">${esc(r.estimation_text)}</p>` : ""}
    </td></tr>`;
  }

  function drawApps() {
    const apps = data.applications;
    const count = (f) => apps.filter(f).length;
    const progs = [...new Set(apps.map((a) => a.programme))];
    const q = query.toLowerCase();
    const rows = apps.filter((a) => !q || [nameOf(a), a.email, a.oxford_email, a.college, a.status, a.programme]
      .some((v) => String(v || "").toLowerCase().includes(q)));
    $("#appsView").innerHTML = `<div class="card" style="padding:14px 16px;">
      <div class="ar-bar">
        <div class="ar-stats">
          <span class="ar-chip"><b>${apps.length}</b> applications</span>
          <span class="ar-chip"><b>${count((a) => a.status === "accepted")}</b> accepted</span>
          <span class="ar-chip"><b>${count((a) => a.status === "rejected")}</b> rejected</span>
          ${count((a) => !["accepted", "rejected"].includes(a.status)) ? `<span class="ar-chip"><b>${count((a) => !["accepted", "rejected"].includes(a.status))}</b> undecided</span>` : ""}
          ${progs.map((p) => `<span class="ar-chip">${esc(p)}: <b>${count((a) => a.programme === p)}</b></span>`).join("")}
        </div>
        <div class="ar-right">
          <input class="msp-input" id="appSearch" placeholder="Search name, email, college…" value="${esc(query)}" aria-label="Search applications">
          <a class="btn ghost" href="/admin/archive/${encodeURIComponent(KEY)}/applications.xlsx">Download spreadsheet</a>
        </div>
      </div>
      <div class="ar-scroll"><table class="ar-table"><thead><tr>
        <th class="num">#</th><th>Name</th><th class="ar-hide-sm">Programme</th><th>Decision</th>
        <th class="num">CV</th><th class="num">Interview</th><th class="num ar-hide-sm">Combined /10</th><th class="num ar-hide-sm">Reviews</th><th class="ar-hide-sm">Decided by</th>
      </tr></thead><tbody>${rows.map((r) => `
        <tr class="ar-row" data-uid="${esc(r.user_id)}" aria-expanded="${open.has(r.user_id)}">
          <td class="num">${r.rank ?? "—"}</td>
          <td>${esc(nameOf(r))}</td>
          <td class="ar-hide-sm">${esc(r.programme)}</td>
          <td><span class="ar-pill ${esc(r.status)}">${esc(r.status)}</span></td>
          <td class="num">${r.review.cv_avg == null ? "—" : `${fmt(r.review.cv_avg, 1)}/${r.review.cv_max}`}</td>
          <td class="num">${r.review.interview_avg == null ? "—" : `${fmt(r.review.interview_avg, 1)}/${r.review.interview_max}`}</td>
          <td class="num ar-hide-sm">${fmt(r.combined_score)}</td>
          <td class="num ar-hide-sm">${r.review.count}</td>
          <td class="ar-hide-sm">${esc(r.decided_by)}</td>
        </tr>${open.has(r.user_id) ? appDetail(r) : ""}`).join("")}</tbody></table></div>
      ${rows.length ? "" : '<p class="ar-muted">Nobody matches that.</p>'}
      <p class="ar-muted" style="margin-top:10px;">Click someone for every reviewer's scores and comments, the decision and their answers.</p>
    </div>`;
  }

  // ── Judging ────────────────────────────────────────────────────────────
  function outcome(r) {
    if (r.converted) return '<span class="ar-pill converted">Converted</span>';
    return r.decision ? `<span class="ar-pill ${esc(r.decision)}">${esc(r.decision)}</span>` : '<span class="ar-muted">—</span>';
  }

  function sheetHtml(s, members) {
    const rubric = data.rubric.map((k) => `${k.key.toUpperCase()} ${fmt(s[k.key])}`).join(" · ");
    const people = members.map((m) => {
      const o = s.overall[m.uid], e = s.individual[m.uid];
      return o != null ? `${esc(m.name)}: ${fmt(o)}/15 overall` : e ? `${esc(m.name)}: E ${fmt(e)}` : "";
    }).filter(Boolean).join(" · ");
    return `<div class="ar-review"><strong>${esc(s.analyst_name || "Analyst")}</strong>
      <span class="ar-muted"> · ${s.team == null ? "no rubric" : `team ${fmt(s.team)} (${rubric})`}${s.updated_at ? ` · ${esc(day(s.updated_at))}` : ""}
      ${s.withdrawn_at ? ` · withdrawn ${esc(day(s.withdrawn_at))}` : ""}</span>
      ${people ? `<p class="ar-text ar-muted">${people}</p>` : ""}
      ${s.comment ? `<p class="ar-text">${esc(s.comment)}</p>` : ""}</div>`;
  }

  function drawJudging() {
    const rows = data.ranking;
    const w = data.weights || {};
    const n = (f) => rows.filter(f).length;
    const groups = data.groups.map((g) => {
      const sheets = data.sheets.filter((s) => s.project_id === g.id);
      const gone = data.withdrawn.filter((s) => s.project_id === g.id);
      return `<article class="card ar-group">
        <div class="ar-group-head"><h3>${esc(g.name)}</h3><span class="ar-muted">${esc(g.slot_label || "no slot")}</span>
          <span class="ar-chip">team avg <b>${fmt(g.team)}</b></span></div>
        <div class="ar-group-body">
          <p class="ar-text ar-muted">${g.members.map((m) => `${esc(m.name)}${m.attendance != null ? ` (${m.attendance}%)` : ""}${m.converted ? " ✓" : ""}`).join(" · ")}</p>
          ${sheets.length ? sheets.map((s) => sheetHtml(s, g.members)).join("") : '<p class="ar-muted">Nobody scored this group.</p>'}
          ${gone.length ? `<p class="ar-muted" style="margin-top:8px;">Withdrawn sheets:</p>${gone.map((s) => sheetHtml(s, g.members)).join("")}` : ""}
        </div></article>`;
    }).join("");
    $("#judgingView").innerHTML = `<div class="card" style="padding:14px 16px;margin-bottom:16px;">
      <div class="ar-bar">
        <div class="ar-stats">
          <span class="ar-chip"><b>${rows.length}</b> ranked</span>
          <span class="ar-chip"><b>${n((r) => r.converted)}</b> converted</span>
          <span class="ar-chip"><b>${n((r) => !r.converted && r.decision === "accept")}</b> accept</span>
          <span class="ar-chip"><b>${n((r) => !r.converted && r.decision === "reject")}</b> reject</span>
        </div>
        <div class="ar-right"><button class="btn ghost" type="button" id="judgingCsv">Download CSV</button></div>
      </div>
      <p class="ar-muted" style="margin:0 0 8px;">Final (out of 100): ${Math.round((w.pitch || 0) * 100)}% pitch, ${Math.round((w.attendance || 0) * 100)}%
        attendance, ${Math.round((w.extra || 0) * 100)}% extra credit (★). Pitch is the average of the Analysts' scores, out of 15.</p>
      <div class="ar-scroll"><table class="ar-table"><thead><tr>
        <th class="num">#</th><th>Name</th><th class="ar-hide-sm">Group</th><th class="num ar-hide-sm">Team</th><th class="num ar-hide-sm">Bonus</th>
        <th class="num">Pitch</th><th class="num">Attend.</th><th class="num">Final</th><th>Outcome</th>
      </tr></thead><tbody>${rows.map((r) => `<tr>
        <td class="num">${r.rank ?? "—"}</td><td>${esc(r.name)}${r.extra ? " ★" : ""}</td>
        <td class="ar-hide-sm">${esc(r.project) || '<span class="ar-muted">no group</span>'}</td>
        <td class="num ar-hide-sm">${fmt(r.team)}</td><td class="num ar-hide-sm">${fmt(r.bonus)}</td>
        <td class="num">${fmt(r.score)}</td><td class="num">${r.attendance == null ? "—" : `${r.attendance}%`}</td>
        <td class="num"><strong>${fmt(r.final, 1)}</strong></td><td>${outcome(r)}</td></tr>`).join("")}</tbody></table></div>
    </div>
    <h3 style="font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:0 0 8px;">Groups: every Analyst's sheet and notes</h3>
    ${groups}`;
  }

  function judgingCsv() {
    // A cell starting = + - @ would run as a formula in Excel: a ' in front keeps it text.
    const q = (v) => { let s = String(v == null ? "" : v); if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
      return `"${s.replace(/"/g, '""')}"`; };
    const lines = [["Rank", "Name", "Email", "Group", "Team", "Bonus", "Pitch", "Attendance %", "Extra credit", "Final", "Outcome"].join(",")];
    data.ranking.forEach((r) => lines.push([r.rank, r.name, r.email, r.project, r.team, r.bonus, r.score, r.attendance,
      r.extra ? "yes" : "", r.final, r.converted ? "converted" : r.decision].map(q).join(",")));
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv" }));
    a.download = `${KEY}_judging.csv`;
    a.click();
  }

  // ── Wiring ─────────────────────────────────────────────────────────────
  document.addEventListener("click", (e) => {
    const tab = e.target.closest(".ar-tab");
    if (tab) {
      document.querySelectorAll(".ar-tab").forEach((t) => { t.classList.toggle("is-on", t === tab); t.setAttribute("aria-selected", t === tab); });
      $("#appsView").classList.toggle("hidden", tab.dataset.view !== "apps");
      $("#judgingView").classList.toggle("hidden", tab.dataset.view !== "judging");
      return;
    }
    if (e.target.closest("#judgingCsv")) return judgingCsv();
    const row = e.target.closest(".ar-row");
    if (row && !e.target.closest("a")) {
      const uid = row.dataset.uid;
      open.has(uid) ? open.delete(uid) : open.add(uid);
      drawApps();
    }
  });
  document.addEventListener("input", (e) => {
    if (e.target.id !== "appSearch") return;
    query = e.target.value;
    const at = e.target.selectionStart;
    drawApps();
    const box = $("#appSearch");
    box.focus();
    box.setSelectionRange(at, at);
  });

  (async () => {
    try {
      const r = await fetch(`/admin/archive/${encodeURIComponent(KEY)}/data`, { credentials: "include" });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `Couldn't load the archive (${r.status})`);
      data = await r.json();
      const when = day(data.archived_at);
      $("#lede").textContent = `Admins only. Archived ${when}${data.archived_by ? ` by ${data.archived_by}` : ""}: applications with every reviewer's scores, comments and the decision, and the Bootcamp's judging, as they were. Nothing here can be changed.`;
      drawApps();
      drawJudging();
    } catch (err) {
      $("#appsView").innerHTML = `<p class="ar-muted">${esc(err.message)}</p>`;
    }
  })();
})();
