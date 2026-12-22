// The Bootcamp board: lectures and announcements. Bootcamp members read and
// download; Analysts also post, edit, attach and delete.
(function () {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  const api = async (url, init) => {
    const r = await fetch(url, { credentials: "include", cache: "no-store", ...init });
    const txt = await r.text();
    let body = {};
    try { body = txt ? JSON.parse(txt) : {}; } catch { /* non-JSON error page */ }
    if (!r.ok) { const e = new Error(body.detail || `HTTP ${r.status}`); e.status = r.status; throw e; }
    return body;
  };
  const send = (method, url, payload) => api(url, {
    method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload || {}),
  });

  const msg = $("#msg");
  function showMsg(text, ok) {
    msg.textContent = text;
    msg.className = "msp-msg msp-msg-" + (ok ? "ok" : "error");
    clearTimeout(showMsg.t);
    if (ok) showMsg.t = setTimeout(() => msg.classList.add("hidden"), 4000);
  }

  let data = null;            // { can_edit, posts, sessions }
  let filter = "";
  let editingId = null;
  let newKind = "lecture";

  const sizeLabel = (n) => n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(n / 1024))} KB`;
  const when = (iso) => iso ? new Date(iso).toLocaleString(undefined,
    { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "";
  // Links in a post become clickable; everything else stays as typed.
  const linkify = (text) => esc(text).replace(/https?:\/\/[^\s<]+[^\s<.,;:!?)"']/g,
    (u) => `<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`);

  // ── Session strip ────────────────────────────────────────────────────────
  function drawNext() {
    const s = data.sessions || [];
    if (!s.length) { $("#next").innerHTML = ""; return; }
    const next = s.find((x) => x.status === "next");
    $("#next").innerHTML = `<div class="bc-next">
      <div>${next ? `<div class="bc-next-label">Next session</div>
        <div class="bc-next-when">${esc(next.date_label)}, ${esc(next.time_label)}</div>
        <div class="bc-next-where">${esc(next.venue)}${next.title ? ` · ${esc(next.title)}` : ""}</div>`
        : '<div class="bc-next-label">Sessions</div><div class="bc-next-when">All six sessions done</div>'}</div>
      <div class="bc-dates">${s.map((x) => `<span class="bc-date is-${x.status}" title="${esc(x.date_label)}, ${esc(x.time_label)}">${esc(x.date_label.replace(/^\w+ /, ""))}</span>`).join("")}</div>
    </div>`;
  }

  // ── Posts ────────────────────────────────────────────────────────────────
  // Each file: its name opens it to read (in the browser, or Microsoft's
  // Office viewer for slides, documents and spreadsheets), plus View and
  // Download. Files the browser can't show (zips, notebooks) only download.
  function fileRow(post, f) {
    const ext = (f.name.split(".").pop() || "").slice(0, 5);
    const base = `/bootcamp/posts/${esc(post.id)}/files/${esc(f.id)}`;
    const viewTitle = f.view === "office" ? "Opens in Microsoft's Office viewer, in a new tab" : "Opens in a new tab";
    return `<div class="bc-file">
      <span class="bc-file-ext">${esc(ext)}</span>
      ${f.view ? `<a href="${base}/view" target="_blank" rel="noopener" title="${viewTitle}">${esc(f.name)}</a>`
               : `<a href="${base}" download>${esc(f.name)}</a>`}
      <span class="bc-file-size">${sizeLabel(f.size || 0)}</span>
      ${f.view ? `<a class="btn ghost bc-file-btn" href="${base}/view" target="_blank" rel="noopener" title="${viewTitle}">View</a>` : ""}
      <a class="btn ghost bc-file-btn" href="${base}" download>Download</a>
      ${data.can_edit ? `<button class="btn ghost bc-file-x" data-act="rmfile" data-id="${esc(post.id)}" data-file="${esc(f.id)}" title="Remove ${esc(f.name)}" aria-label="Remove ${esc(f.name)}">✕</button>` : ""}
    </div>`;
  }

  function postHtml(p) {
    if (editingId === p.id) return editHtml(p);
    const edited = p.updated_at ? ` · edited${p.updated_by_name ? ` by ${esc(p.updated_by_name)}` : ""} ${esc(when(p.updated_at))}` : "";
    return `<article class="card bc-post" id="post-${esc(p.id)}">
      <div class="bc-post-top">
        <span class="bc-kind is-${esc(p.kind)}">${p.kind === "lecture" ? "Lecture" : "Announcement"}</span>
        <span class="bc-meta">${esc(p.author_name)} · ${esc(when(p.created_at))}${edited}</span>
      </div>
      <h3>${esc(p.title)}</h3>
      ${p.body ? `<div class="bc-body">${linkify(p.body)}</div>` : ""}
      ${p.files.length ? `<div class="bc-files">${p.files.map((f) => fileRow(p, f)).join("")}</div>` : ""}
      ${data.can_edit ? `<div class="bc-edit-row">
        <button class="btn ghost" data-act="edit" data-id="${esc(p.id)}">Edit</button>
        <label class="btn ghost" style="cursor:pointer;">Add files
          <input type="file" multiple hidden data-act="addfiles" data-id="${esc(p.id)}"></label>
        <button class="btn ghost" data-act="email" data-id="${esc(p.id)}">${p.email && p.email.done ? "Email again" : p.email ? "Finish emailing" : "Email to Bootcamp"}</button>
        <button class="btn ghost" data-act="delete" data-id="${esc(p.id)}">Delete</button>
        <span class="bc-progress" id="prog-${esc(p.id)}"></span>
      </div>
      ${emailLine(p)}` : ""}
    </article>`;
  }

  // Whether (and how far) a post has been emailed: Analysts only.
  function emailLine(p) {
    const e = p.email;
    if (!e) return "";
    const failed = e.failed ? ` · ${e.failed} couldn't be sent` : "";
    return e.done
      ? `<div class="bc-emailed is-done">✓ Emailed to ${e.sent} member${e.sent === 1 ? "" : "s"}${e.by_name ? ` by ${esc(e.by_name)}` : ""} · ${esc(when(e.at))}${failed}</div>`
      : `<div class="bc-emailed">Emailing stopped part-way: ${e.sent} of ${e.total} sent${failed}. Press Finish emailing to send the rest.</div>`;
  }

  // Email a post to the Bootcamp, a batch per request, until everyone has it.
  async function emailPost(postId, again, progressEl) {
    let first = true, sent = 0;
    for (;;) {
      const d = await send("POST", `/bootcamp/posts/${encodeURIComponent(postId)}/email`, { again: again && first });
      first = false;
      replacePost(d.post);
      sent = d.post.email ? d.post.email.sent : sent;
      const total = d.post.email ? d.post.email.total : 0;
      if (progressEl && progressEl.isConnected) progressEl.textContent = d.remaining ? `Emailing… ${sent} of ${total}` : "";
      if (!d.remaining) break;
    }
    drawFeed();
    const e = (data.posts.find((p) => p.id === postId) || {}).email || {};
    const members = (n) => `${n} member${n === 1 ? "" : "s"}`;
    showMsg(e.failed ? `Emailed ${members(e.sent)}; ${e.failed} couldn't be sent.` : `Emailed to ${members(e.sent)} of the Bootcamp.`, !e.failed);
  }

  function editHtml(p) {
    return `<article class="card bc-post bc-form" id="post-${esc(p.id)}">
      <div class="bc-kinds" role="group" aria-label="Kind of post">
        ${["lecture", "announcement"].map((k) => `<button type="button" class="bc-tab${p.kind === k ? " is-on" : ""}" data-editkind="${k}">${k === "lecture" ? "Lecture" : "Announcement"}</button>`).join("")}
      </div>
      <input class="msp-input" id="editTitle" maxlength="150" value="${esc(p.title)}" aria-label="Title">
      <textarea class="msp-input" id="editBody" maxlength="10000" aria-label="Post">${esc(p.body)}</textarea>
      <div class="bc-actions">
        <button class="btn primary" data-act="save" data-id="${esc(p.id)}">Save</button>
        <button class="btn ghost" data-act="cancel">Cancel</button>
      </div>
    </article>`;
  }

  function drawFeed() {
    const posts = (data.posts || []).filter((p) => !filter || p.kind === filter);
    $("#filters").classList.toggle("hidden", !(data.posts || []).length);
    $("#feed").innerHTML = posts.length ? posts.map(postHtml).join("")
      : `<p class="bc-empty">${(data.posts || []).length ? "Nothing here yet."
        : data.can_edit ? "No posts yet. Write the first one above." : "Nothing posted yet. Lectures and announcements will appear here."}</p>`;
  }

  function replacePost(post) {
    const i = data.posts.findIndex((x) => x.id === post.id);
    if (i >= 0) data.posts[i] = post; else data.posts.unshift(post);
  }

  // Attach files one at a time (each is its own request, so one bad file
  // doesn't lose the rest), showing progress beside the post.
  async function upload(postId, files, progressEl) {
    let post = null, failed = [];
    for (let i = 0; i < files.length; i++) {
      if (progressEl) progressEl.textContent = `Uploading ${i + 1} of ${files.length}: ${files[i].name}…`;
      const form = new FormData();
      form.append("file", files[i]);
      try {
        post = (await api(`/bootcamp/posts/${encodeURIComponent(postId)}/files`, { method: "POST", body: form })).post;
      } catch (err) { failed.push(`${files[i].name} (${err.message})`); }
    }
    if (progressEl) progressEl.textContent = "";
    if (failed.length) showMsg(`Couldn't attach ${failed.join("; ")}`, false);
    return post;
  }

  // ── Actions ──────────────────────────────────────────────────────────────
  document.addEventListener("click", async (e) => {
    const kindBtn = e.target.closest("#composer [data-kind]");
    if (kindBtn) {
      newKind = kindBtn.dataset.kind;
      document.querySelectorAll("#composer [data-kind]").forEach((b) => {
        b.classList.toggle("is-on", b === kindBtn); b.setAttribute("aria-pressed", b === kindBtn ? "true" : "false");
      });
      return;
    }
    const editKind = e.target.closest("[data-editkind]");
    if (editKind) {
      editKind.parentElement.querySelectorAll("[data-editkind]").forEach((b) => b.classList.toggle("is-on", b === editKind));
      return;
    }
    const filt = e.target.closest("#filters [data-filter]");
    if (filt) {
      filter = filt.dataset.filter;
      document.querySelectorAll("#filters [data-filter]").forEach((b) => b.classList.toggle("is-on", b === filt));
      drawFeed();
      return;
    }
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const id = btn.dataset.id;
    try {
      if (btn.dataset.act === "edit") { editingId = id; drawFeed(); $("#editTitle").focus(); }
      else if (btn.dataset.act === "cancel") { editingId = null; drawFeed(); }
      else if (btn.dataset.act === "save") {
        const card = btn.closest("article");
        const kind = (card.querySelector("[data-editkind].is-on") || {}).dataset?.editkind || "announcement";
        btn.disabled = true;
        const d = await send("PUT", `/bootcamp/posts/${encodeURIComponent(id)}`,
          { kind, title: $("#editTitle").value, body: $("#editBody").value });
        replacePost(d.post); editingId = null; drawFeed(); showMsg("Saved.", true);
      } else if (btn.dataset.act === "delete") {
        // Two clicks, not a pop-up.
        if (!btn.dataset.sure) {
          btn.dataset.sure = "1"; btn.textContent = "Sure? Click again to delete it and its files";
          setTimeout(() => { if (btn.isConnected) { delete btn.dataset.sure; btn.textContent = "Delete"; } }, 4000);
          return;
        }
        await send("DELETE", `/bootcamp/posts/${encodeURIComponent(id)}`);
        data.posts = data.posts.filter((p) => p.id !== id); drawFeed(); showMsg("Deleted.", true);
      } else if (btn.dataset.act === "email") {
        const post = data.posts.find((p) => p.id === id) || {};
        const again = !!(post.email && post.email.done);
        if (!btn.dataset.sure) {
          btn.dataset.sure = "1";
          btn.textContent = `Sure? Click again to email ${data.member_count || "all"} Bootcamp member${data.member_count === 1 ? "" : "s"}${again ? " again" : ""}`;
          setTimeout(() => { if (btn.isConnected && !btn.disabled) { delete btn.dataset.sure; drawFeed(); } }, 5000);
          return;
        }
        btn.disabled = true;
        await emailPost(id, again, $(`#prog-${CSS.escape(id)}`));
      } else if (btn.dataset.act === "rmfile") {
        if (!btn.dataset.sure) {
          btn.dataset.sure = "1"; btn.textContent = "Remove?";
          setTimeout(() => { if (btn.isConnected) { delete btn.dataset.sure; btn.textContent = "✕"; } }, 4000);
          return;
        }
        const d = await send("DELETE", `/bootcamp/posts/${encodeURIComponent(id)}/files/${encodeURIComponent(btn.dataset.file)}`);
        replacePost(d.post); drawFeed();
      }
    } catch (err) { showMsg(err.message, false); btn.disabled = false; }
  });

  // Keep what an Analyst is writing to a group through redraws.
  const draftOf = (id) => (mailDraft[id] = mailDraft[id] || { subject: "", body: "", off: new Set() });
  document.addEventListener("input", (e) => {
    const t = e.target;
    if (t.dataset.mailSubject) draftOf(t.dataset.mailSubject).subject = t.value;
    else if (t.dataset.mailBody) draftOf(t.dataset.mailBody).body = t.value;
  });
  document.addEventListener("change", (e) => {
    const t = e.target;
    if (!t.dataset.mailTo) return;
    const off = draftOf(t.dataset.mailTo).off;
    if (t.checked) off.delete(t.value); else off.add(t.value);
  });

  document.addEventListener("change", async (e) => {
    const inp = e.target.closest('input[data-act="addfiles"]');
    if (!inp || !inp.files.length) return;
    const id = inp.dataset.id;
    const post = await upload(id, [...inp.files], $(`#prog-${CSS.escape(id)}`));
    if (post) { replacePost(post); drawFeed(); showMsg(`${inp.files.length} file${inp.files.length === 1 ? "" : "s"} attached.`, true); }
  });

  // Files waiting to go with the new post. Picking again, or dropping more
  // in, adds to the list instead of replacing it (a file input on its own
  // forgets the last pick), and each can be taken off before posting.
  let staged = [];
  const MAX_BYTES = 25 * 1024 * 1024;
  function stage(files) {
    const tooBig = [];
    for (const f of files) {
      if (f.size > MAX_BYTES) { tooBig.push(f.name); continue; }
      if (!staged.some((s) => s.name === f.name && s.size === f.size)) staged.push(f);
    }
    if (tooBig.length) showMsg(`Over 25 MB, so not added: ${tooBig.join(", ")}`, false);
    drawStaged();
  }
  function drawStaged() {
    $("#newStaged").innerHTML = staged.map((f, i) => `<div class="bc-file">
        <span class="bc-file-ext">${esc((f.name.split(".").pop() || "").slice(0, 5))}</span>
        <span>${esc(f.name)}</span><span class="bc-file-size">${sizeLabel(f.size)}</span>
        <button type="button" class="btn ghost bc-file-x" data-unstage="${i}" title="Take ${esc(f.name)} off" aria-label="Take ${esc(f.name)} off">✕</button>
      </div>`).join("");
  }
  $("#newFiles").addEventListener("change", (e) => { stage([...e.target.files]); e.target.value = ""; });
  $("#newStaged").addEventListener("click", (e) => {
    const b = e.target.closest("[data-unstage]");
    if (b) { staged.splice(+b.dataset.unstage, 1); drawStaged(); }
  });
  // Drop files on the new-post box to add them, or on a post (Analysts) to attach them straight away.
  const isFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  document.addEventListener("dragover", (e) => {
    if (!isFiles(e) || !data || !data.can_edit) return;
    const zone = e.target.closest("#newDrop, .bc-post");
    if (!zone) return;
    e.preventDefault();
    document.querySelectorAll(".is-over").forEach((z) => z !== zone && z.classList.remove("is-over"));
    zone.classList.add("is-over");
  });
  document.addEventListener("dragleave", (e) => {
    const zone = e.target.closest("#newDrop, .bc-post");
    if (zone && !zone.contains(e.relatedTarget)) zone.classList.remove("is-over");
  });
  document.addEventListener("drop", async (e) => {
    if (!isFiles(e) || !data || !data.can_edit) return;
    const zone = e.target.closest("#newDrop, .bc-post");
    if (!zone) return;
    e.preventDefault();
    zone.classList.remove("is-over");
    const files = [...e.dataTransfer.files];
    if (zone.id === "newDrop") { stage(files); return; }
    const id = zone.id.replace(/^post-/, "");
    const post = await upload(id, files, $(`#prog-${CSS.escape(id)}`));
    if (post) { replacePost(post); drawFeed(); showMsg(`${files.length} file${files.length === 1 ? "" : "s"} attached.`, true); }
  });

  $("#newPost").addEventListener("click", async () => {
    const btn = $("#newPost"), files = staged.slice();
    btn.disabled = true;
    try {
      let post = (await send("POST", "/bootcamp/posts",
        { kind: newKind, title: $("#newTitle").value, body: $("#newBody").value })).post;
      replacePost(post); drawFeed();
      if (files.length) post = (await upload(post.id, files, $("#newProgress"))) || post;
      replacePost(post); drawFeed();
      const email = $("#newEmail").checked;
      $("#newTitle").value = ""; $("#newBody").value = ""; staged = []; drawStaged(); $("#newEmail").checked = false;
      showMsg("Posted. Bootcamp members can see it now.", true);
      if (email) await emailPost(post.id, false, $("#newProgress"));
    } catch (err) { showMsg(err.message, false); }
    btn.disabled = false;
  });

  // ── Attendance ───────────────────────────────────────────────────────────
  // Members see their own marks and percentage; Analysts mark a session at a
  // time and see everyone. Present counts as a full session, late as 0.8 of
  // one (as the server counts it); excused doesn't count either way; unmarked
  // sessions don't count yet.
  const MARK_LABEL = { present: "Present", late: "Late", absent: "Absent", excused: "Excused" };
  const MARK_KEY = { present: "P", late: "L", absent: "A", excused: "E" };
  let att = null, attSession = null, attSearch = "";
  const pctText = (p) => p == null ? "—" : `${p}%`;
  const LOW = 60;                                 // below this, shown in red

  const CREDIT = { present: 1, late: 0.8, absent: 0 };
  function summary(marks) {
    const counted = Object.values(marks).filter((m) => m in CREDIT);
    const attended = Math.round(10 * counted.reduce((a, m) => a + CREDIT[m], 0)) / 10;
    return { attended, counted: counted.length, percent: counted.length ? Math.round(100 * attended / counted.length) : null };
  }

  function drawMine() {
    const me = att.mine, sum = summary(me.marks);
    $("#attendanceView").innerHTML = `
      <div class="card bc-att-me">
        <div class="bc-pct${sum.percent != null && sum.percent < LOW ? " is-low" : ""}">${pctText(sum.percent)}</div>
        <div class="bc-pct-sub">${sum.counted
          ? `You've attended <strong>${sum.attended} of ${sum.counted}</strong> session${sum.counted === 1 ? "" : "s"} so far.`
          : "Nothing recorded yet. Your attendance shows here once the Analysts take the register."}
          <br>Present counts as a full session and late as 0.8 of one; excused sessions don't count against you.</div>
      </div>
      <div class="card">${att.sessions.map((x) => {
        const m = me.marks[x.date];
        const tag = m ? `<span class="bc-mark is-${m}">${MARK_LABEL[m]}</span>`
          : `<span class="bc-mark">${x.status === "done" ? "Not recorded" : x.status === "next" ? "Next" : "Upcoming"}</span>`;
        return `<div class="bc-sess"><div><strong>Session ${x.number}</strong>${x.title ? ` · ${esc(x.title)}` : ""}
          <div class="bc-sess-when">${esc(x.date_label)}, ${esc(x.time_label)}</div></div>${tag}</div>`;
      }).join("")}</div>`;
  }

  function defaultSession() {
    const done = att.sessions.filter((x) => x.status === "done");
    return (done[done.length - 1] || att.sessions[0] || {}).date;
  }

  function drawRegister() {
    const sid = attSession;
    const sess = att.sessions.find((x) => x.date === sid) || {};
    const q = attSearch.trim().toLowerCase();
    const rows = att.members.filter((m) => !q || m.name.toLowerCase().includes(q) || (m.email || "").toLowerCase().includes(q));
    const counts = { present: 0, late: 0, absent: 0, excused: 0, none: 0 };
    att.members.forEach((m) => { counts[m.marks[sid] || "none"]++; });
    const grid = `<div class="bc-grid-wrap"><table class="bc-grid">
      <thead><tr><th>Everyone</th>${att.sessions.map((x) => `<th title="${esc(x.date_label)}">S${x.number}</th>`).join("")}<th>Attendance</th></tr></thead>
      <tbody>${att.members.map((m) => {
        const sum = summary(m.marks);
        return `<tr><td>${esc(m.name)}</td>${att.sessions.map((x) => {
          const k = m.marks[x.date];
          return `<td class="${k ? `m-${k}` : ""}">${k ? MARK_KEY[k] : "·"}</td>`;
        }).join("")}<td class="${sum.percent != null && sum.percent < LOW ? "is-low" : ""}">${pctText(sum.percent)}</td></tr>`;
      }).join("")}</tbody></table></div>
      <p class="bc-key">P present · L late · A absent · E excused · · not recorded. Attendance = (present + 0.8 × late) ÷ sessions recorded, not counting excused.</p>`;
    $("#attendanceView").innerHTML = `
      <div class="bc-att-sessions" role="group" aria-label="Session">${att.sessions.map((x) =>
        `<button type="button" class="bc-tab${x.date === sid ? " is-on" : ""}" data-sess="${esc(x.date)}">S${x.number} · ${esc(x.date_label.replace(/^\w+ /, ""))}</button>`).join("")}</div>
      <div class="bc-att-tools">
        <input class="msp-input" id="attSearch" placeholder="Search by name or email" value="${esc(attSearch)}" aria-label="Search members">
        <button class="btn ghost" data-att-all="present">Unrecorded → Present</button>
        <button class="btn ghost" data-att-all="absent">Unrecorded → Absent</button>
        <button class="btn ghost" id="attCsv">Download CSV</button>
      </div>
      <p class="bc-att-count"><strong>Session ${sess.number || ""}${sess.title ? `: ${esc(sess.title)}` : ""}</strong> · ${esc(sess.date_label || "")} ·
        ${counts.present} present · ${counts.late} late · ${counts.absent} absent · ${counts.excused} excused · ${counts.none} not recorded</p>
      <div class="card bc-reg">${rows.map((m) => {
        const sum = summary(m.marks), cur = m.marks[sid];
        return `<div class="bc-reg-row">
          <div class="bc-reg-who"><strong>${esc(m.name)}</strong><span>${esc(m.email)}</span></div>
          <span class="bc-reg-pct${sum.percent != null && sum.percent < LOW ? " is-low" : ""}" title="Attendance so far">${pctText(sum.percent)}</span>
          <div class="bc-seg" role="group" aria-label="${esc(m.name)}">${att.marks.map((k) =>
            `<button type="button" class="${cur === k ? `is-${k}` : ""}" data-mark="${k}" data-uid="${esc(m.uid)}"
               title="${MARK_LABEL[k]}${cur === k ? " (click again to clear)" : ""}" aria-pressed="${cur === k}">${MARK_KEY[k]}</button>`).join("")}</div>
        </div>`;
      }).join("") || '<p class="bc-empty" style="padding:14px;">Nobody matches.</p>'}</div>
      ${grid}`;
    const search = $("#attSearch");
    search.addEventListener("input", () => {
      attSearch = search.value; const pos = search.selectionStart;
      drawRegister(); const again = $("#attSearch"); again.focus(); again.setSelectionRange(pos, pos);
    });
  }

  async function saveMarks(changes) {
    const sid = attSession, before = {};
    att.members.forEach((m) => { if (m.uid in changes) before[m.uid] = m.marks[sid]; });
    const apply = (vals) => att.members.forEach((m) => {
      if (!(m.uid in vals)) return;
      if (vals[m.uid]) m.marks[sid] = vals[m.uid]; else delete m.marks[sid];
    });
    apply(changes); drawRegister();               // show it straight away
    try {
      await send("PUT", `/bootcamp/attendance/${encodeURIComponent(sid)}`, { marks: changes });
    } catch (err) {
      apply(Object.fromEntries(Object.keys(changes).map((u) => [u, before[u] || null]))); drawRegister();
      showMsg(err.message, false);
    }
  }

  function csv() {
    const head = ["Name", "Email", ...att.sessions.map((x) => `S${x.number} ${x.date}`), "Attended", "Counted", "Attendance %"];
    const lines = att.members.map((m) => {
      const sum = summary(m.marks);
      return [m.name, m.email, ...att.sessions.map((x) => MARK_LABEL[m.marks[x.date]] || ""), sum.attended, sum.counted,
              sum.percent == null ? "" : sum.percent];
    });
    const cell = (v) => { let s = String(v); if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s;   // never a formula
      return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s; };
    const blob = new Blob([[head, ...lines].map((r) => r.map(cell).join(",")).join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = "bootcamp_attendance.csv"; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  document.addEventListener("click", (e) => {
    if (!att || !att.can_edit) return;
    const sess = e.target.closest("[data-sess]");
    if (sess) { attSession = sess.dataset.sess; drawRegister(); return; }
    const mark = e.target.closest("[data-mark]");
    if (mark) {
      const m = att.members.find((x) => x.uid === mark.dataset.uid);
      const k = mark.dataset.mark;
      saveMarks({ [m.uid]: m.marks[attSession] === k ? null : k });   // clicking the current mark clears it
      return;
    }
    const all = e.target.closest("[data-att-all]");
    if (all) {
      const changes = {};
      att.members.forEach((m) => { if (!m.marks[attSession]) changes[m.uid] = all.dataset.attAll; });
      if (!Object.keys(changes).length) { showMsg("Everyone already has a mark for this session.", true); return; }
      saveMarks(changes);
      return;
    }
    if (e.target.closest("#attCsv")) csv();
  });

  async function loadAttendance() {
    try {
      att = await api("/bootcamp/attendance");
    } catch (err) { $("#attendanceView").innerHTML = `<p class="bc-empty">Couldn't load attendance: ${esc(err.message)}</p>`; return; }
    if (att.can_edit) { attSession = attSession || defaultSession(); drawRegister(); } else drawMine();
  }

  // ── Group projects ───────────────────────────────────────────────────────
  // Members start a project (name + description), share its code to let
  // people straight in, or accept requests to join. Everyone sees every
  // project and its members' Oxford emails. One project per member.
  let pj = null, pjEditing = null, pjLeaving = null;      // pjEditing: the project being renamed

  const memberRows = (p) => `<div class="bc-pj-members">${p.members.map((m) => `
    <div class="bc-pj-member"><span>${esc(m.name)}${m.is_owner ? '<span class="bc-pj-lead">runs it</span>' : ""}</span>
      ${m.email ? `<a href="mailto:${esc(m.email)}">${esc(m.email)}</a>` : '<span class="msp-muted">no email on file</span>'}</div>`).join("")}</div>`;

  function myProjectHtml(p) {
    const edit = pjEditing === p.id && p.is_owner;
    return `<article class="card bc-pj is-mine" id="pj-${esc(p.id)}">
      <div class="bc-pj-top"><span class="bc-pj-tag">Your project</span>
        <span class="bc-meta">${p.members.length} member${p.members.length === 1 ? "" : "s"}</span></div>
      ${edit ? `<div class="bc-form" style="margin-top:10px;">
          <input class="msp-input" id="pjEditName" maxlength="80" value="${esc(p.name)}" aria-label="Project name">
          <textarea class="msp-input" id="pjEditDesc" maxlength="2000" aria-label="Description">${esc(p.description)}</textarea>
          <div class="bc-actions"><button class="btn primary" data-pj="save" data-id="${esc(p.id)}">Save</button>
            <button class="btn ghost" data-pj="cancel-edit">Cancel</button></div></div>`
        : `<h3 style="margin-top:8px;">${esc(p.name)}</h3>${p.description ? `<p class="bc-pj-desc">${linkify(p.description)}</p>` : ""}`}
      ${p.is_owner ? `<div class="bc-pj-code"><strong>${esc(p.code)}</strong>
          <span>Your join code. Anyone in the Bootcamp who enters it joins straight away, so only share it with people you want in.</span>
          <button class="btn ghost" data-pj="copy" data-code="${esc(p.code)}">Copy</button>
          <button class="btn ghost" data-pj="newcode" data-id="${esc(p.id)}" title="The old code stops working">New code</button></div>` : ""}
      ${p.is_owner && (p.requests || []).length ? `<div class="bc-pj-sub">Asking to join</div>${p.requests.map((r) => `
        <div class="bc-pj-req"><div><strong>${esc(r.name)}</strong> · <a href="mailto:${esc(r.email)}">${esc(r.email)}</a></div>
          <button class="btn primary" data-pj="accept" data-id="${esc(p.id)}" data-uid="${esc(r.uid)}">Accept</button>
          <button class="btn ghost" data-pj="decline" data-id="${esc(p.id)}" data-uid="${esc(r.uid)}">Decline</button></div>`).join("")}` : ""}
      ${w7MemberHtml(p)}
      ${submissionHtml(p)}
      <div class="bc-pj-sub">Members</div>${memberRows(p)}
      ${pjLeaving === p.id ? `<div class="bc-pj-confirm"><span>Leave <strong>${esc(p.name)}</strong>?
          ${p.members.length === 1 ? "You're the only member, so the project will be removed." : p.is_owner ? "The longest-standing member will take over running it." : "You'll need the code or a new request to rejoin."}</span>
          <button class="btn bc-danger" data-pj="leave-yes" data-id="${esc(p.id)}">Leave</button>
          <button class="btn ghost" data-pj="leave-no">Cancel</button></div>`
        : `<div class="bc-pj-actions">${p.is_owner && !edit ? `<button class="btn ghost" data-pj="edit" data-id="${esc(p.id)}">Edit name and description</button>` : ""}
          <button class="btn ghost" data-pj="leave" data-id="${esc(p.id)}">Leave project</button></div>`}
    </article>`;
  }

  function otherProjectHtml(p) {
    const canAsk = pj.is_member && !pj.in_project;
    return `<article class="card bc-pj">
      <div class="bc-pj-top"><h3>${esc(p.name)}</h3>
        <span class="bc-meta">${p.members.length} member${p.members.length === 1 ? "" : "s"} · run by ${p.owner ? esc(p.owner_name) : "the Analysts"}</span></div>
      ${p.description ? `<p class="bc-pj-desc">${linkify(p.description)}</p>` : ""}
      ${memberRows(p)}
      <div class="bc-pj-actions">
        ${canAsk ? (p.requested
          ? `<span class="bc-meta">Request sent. ${p.owner ? esc(p.owner_name) : "The Analysts"} will see it.</span><button class="btn ghost" data-pj="unrequest" data-id="${esc(p.id)}">Cancel request</button>`
          : `<button class="btn" data-pj="request" data-id="${esc(p.id)}">Request to join</button>`) : ""}
        ${pj.can_moderate ? `<button class="btn ghost" data-pj="remove" data-id="${esc(p.id)}">Remove project</button>` : ""}
      </div>
    </article>`;
  }

  // ── Mini-project presentations ────────────────────────────────────────────
  // Twenty-minute slots on two evenings; one per group. Members book for their
  // own group; Analysts choose a group first and can book or free any slot.
  let presFor = "";                  // Analysts: the group they're booking for
  function presentationHtml() {
    const sched = pj.presentations;
    if (!sched || !sched.slots.length) return "";
    const mine = pj.projects.find((p) => p.is_member);
    const target = pj.can_moderate ? pj.projects.find((p) => p.id === presFor) : mine;
    const days = [];
    sched.slots.forEach((sl) => {
      let d = days.find((x) => x.day === sl.day);
      if (!d) days.push(d = { day: sl.day, label: sl.day_label, venue: sl.venue, slots: [] });
      d.slots.push(sl);
    });
    const myBooked = target && target.presentation;
    const slotBtn = (sl) => {
      const t = sl.taken;
      const ours = t && target && t.group_id === target.id;
      if (t) {
        return `<div class="bc-pres-slot${ours ? " is-ours" : " is-taken"}"><span class="bc-pres-time">${esc(sl.time)}</span>
          <span class="bc-pres-who">${esc(t.group_name)}</span>
          ${ours || pj.can_moderate ? `<button class="btn ghost" data-pj="pres-cancel" data-id="${esc(t.group_id)}" data-name="${esc(t.group_name)}">Free</button>` : ""}</div>`;
      }
      return `<div class="bc-pres-slot"><span class="bc-pres-time">${esc(sl.time)}</span><span class="bc-pres-who msp-muted">free</span>
        ${target ? `<button class="btn${myBooked ? " ghost" : " primary"}" data-pj="pres-book" data-id="${esc(target.id)}" data-slot="${esc(sl.key)}">${myBooked ? "Move here" : "Book"}</button>` : ""}</div>`;
    };
    const intro = pj.can_moderate
      ? `<div class="bc-w7-book"><select class="msp-input" id="presFor" aria-label="Group to book for">
           <option value="">Book or move a slot for…</option>${pj.projects.filter((p) => p.members.length).map((p) =>
             `<option value="${esc(p.id)}"${p.id === presFor ? " selected" : ""}>${esc(p.name)}${p.presentation ? " (booked)" : ""}</option>`).join("")}</select>
         <span class="bc-meta">${sched.booked} of ${sched.groups} groups booked${(sched.unbooked || []).length ? `. Not yet: ${sched.unbooked.map(esc).join(", ")}` : ""}</span></div>`
      : mine ? `<p class="bc-hint">One ${sched.minutes}-minute slot per group. Anyone in ${esc(mine.name)} can book, move or free it.
           ${mine.presentation ? `<strong>Booked: ${esc(slotLabel(mine.presentation))}.</strong>` : "<strong>Not booked yet.</strong>"}</p>`
      : '<p class="bc-hint">Join a group to book its slot.</p>';
    return `<div class="card" style="padding:14px 18px;margin-bottom:18px;"><h3 style="margin:0 0 6px;">Mini-project presentations</h3>
      ${intro}
      <div class="bc-pres-days">${days.map((d) => `<div class="bc-pres-day"><div class="bc-pj-sub">${esc(d.label)} · ${esc(d.venue)}</div>
        ${d.slots.map(slotBtn).join("")}</div>`).join("")}</div></div>`;
  }
  function slotLabel(key) {
    const sl = ((pj.presentations || {}).slots || []).find((x) => x.key === key);
    return sl ? `${sl.day_label}, ${sl.time}, ${sl.venue}` : key;
  }
  document.addEventListener("change", (e) => {
    if (e.target.id === "presFor") { presFor = e.target.value; drawProjects(); }
  });

  // ── Group submissions ─────────────────────────────────────────────────────
  // The group's handed-in work: files and a note. Anyone in the group adds
  // or takes off files and edits the note; Analysts open them; nobody else
  // sees the section at all (the server doesn't send it to them).
  const subNote = {};                // project id -> the note being written, kept across redraws
  function subFileRow(p, f, canEdit) {
    const ext = (f.name.split(".").pop() || "").slice(0, 5);
    const base = `/bootcamp/projects/${esc(p.id)}/submission/files/${esc(f.id)}`;
    const viewTitle = f.view === "office" ? "Opens in Microsoft's Office viewer, in a new tab" : "Opens in a new tab";
    return `<div class="bc-file">
      <span class="bc-file-ext">${esc(ext)}</span>
      <span>${f.view ? `<a href="${base}/view" target="_blank" rel="noopener" title="${viewTitle}">${esc(f.name)}</a>`
                     : `<a href="${base}" download>${esc(f.name)}</a>`}
        <span class="bc-meta" style="display:block;">${esc(f.by_name)}${f.at ? ` · ${esc(when(f.at))}` : ""}</span></span>
      <span class="bc-file-size">${sizeLabel(f.size || 0)}</span>
      ${f.view ? `<a class="btn ghost bc-file-btn" href="${base}/view" target="_blank" rel="noopener" title="${viewTitle}">View</a>` : ""}
      <a class="btn ghost bc-file-btn" href="${base}" download>Download</a>
      ${canEdit ? `<button class="btn ghost bc-file-x" data-pj="sub-rm" data-id="${esc(p.id)}" data-file="${esc(f.id)}" data-name="${esc(f.name)}" title="Take ${esc(f.name)} off" aria-label="Take ${esc(f.name)} off">✕</button>` : ""}
    </div>`;
  }
  function submissionHtml(p) {
    const sub = p.submission;
    if (!sub) return "";
    const status = sub.files.length
      ? `${sub.files.length} file${sub.files.length === 1 ? "" : "s"}${sub.updated_at ? ` · last changed by ${esc(sub.updated_by_name)}, ${esc(when(sub.updated_at))}` : ""}`
      : "Nothing handed in yet";
    const note = subNote[p.id] !== undefined ? subNote[p.id] : sub.note;
    return `<div class="bc-notes bc-sub"><div class="bc-pj-sub">Submission · only ${sub.can_edit ? "your group" : "the group"} and the Analysts see this</div>
      <div class="bc-meta" style="margin:2px 0 4px;">${status}</div>
      ${sub.files.map((f) => subFileRow(p, f, sub.can_edit)).join("")}
      ${sub.can_edit ? `
        <div class="bc-w7-book"><label class="btn ghost" style="cursor:pointer;">Add files
          <input type="file" multiple hidden data-sub-files="${esc(p.id)}"></label>
          <span class="bc-meta" id="subProg-${esc(p.id)}">Anyone in the group can add files or take them off. Up to 25 MB each.</span></div>
        <textarea class="msp-input" data-sub-note="${esc(p.id)}" maxlength="3000" rows="3" placeholder="A note for the Analysts: what's in the files, where to start" aria-label="Submission note">${esc(note)}</textarea>
        <div class="bc-w7-book"><button class="btn ghost" data-pj="sub-note" data-id="${esc(p.id)}">Save note</button></div>`
        : sub.note ? `<p class="bc-pj-desc" style="white-space:pre-wrap;">${linkify(sub.note)}</p>` : ""}
    </div>`;
  }
  // Analysts: which groups have handed something in.
  function subSummaryHtml() {
    if (!pj.can_moderate) return "";
    const groups = pj.projects.filter((p) => p.submission && p.members.length);
    if (!groups.length) return "";
    const done = groups.filter((p) => p.submission.files.length), not = groups.filter((p) => !p.submission.files.length);
    return `<div class="card" style="padding:14px 18px;margin-bottom:18px;"><h3 style="margin:0 0 6px;">Submissions · ${done.length} of ${groups.length} groups</h3>
      ${done.length ? done.map((p) => `<div class="bc-meta"><a href="#pj-${esc(p.id)}">${esc(p.name)}</a>: ${p.submission.files.length} file${p.submission.files.length === 1 ? "" : "s"}${p.submission.updated_at ? `, last changed ${esc(when(p.submission.updated_at))}` : ""}</div>`).join("") : ""}
      ${not.length ? `<p class="bc-hint" style="margin-top:8px;">Nothing yet: ${not.map((p) => esc(p.name)).join(", ")}</p>` : ""}</div>`;
  }
  async function uploadSubmission(id, files) {
    const prog = $(`#subProg-${CSS.escape(id)}`), failed = [];
    let ok = 0;
    for (let i = 0; i < files.length; i++) {
      if (files[i].size > 25 * 1024 * 1024) { failed.push(`${files[i].name} (over 25 MB)`); continue; }
      if (prog) prog.textContent = `Uploading ${i + 1} of ${files.length}: ${files[i].name}…`;
      const form = new FormData();
      form.append("file", files[i]);
      try { await api(`/bootcamp/projects/${encodeURIComponent(id)}/submission/files`, { method: "POST", body: form }); ok++; }
      catch (err) { failed.push(`${files[i].name} (${err.message})`); }
    }
    if (failed.length) showMsg(`Couldn't upload ${failed.join("; ")}`, false);
    else if (ok) showMsg(`${ok} file${ok === 1 ? "" : "s"} added to the submission.`, true);
    await loadProjects();
  }
  document.addEventListener("change", (e) => {
    const inp = e.target.closest("input[data-sub-files]");
    if (inp && inp.files.length) { const files = [...inp.files]; inp.value = ""; uploadSubmission(inp.dataset.subFiles, files); }
  });
  document.addEventListener("input", (e) => {
    if (e.target.dataset && e.target.dataset.subNote) subNote[e.target.dataset.subNote] = e.target.value;
  });

  // ── Week 7 check-ins ──────────────────────────────────────────────────────
  // Members mark when they're free (the interview grid, for 22–28 Nov);
  // everyone in the group sees how many of them are free in each slot. An
  // Analyst picks a slot and books a 30-minute check-in with one Analyst,
  // which invites the whole group. Notes on a group are for admins only.
  const w7Mine = {};                 // project id -> Set of slot ms (the member's own, while editing)
  const w7Pick = {};                 // project id -> slot ms an Analyst has picked to book
  const mailDraft = {};              // project id -> {subject, body, off: Set of uids left off}, kept across redraws

  // Analysts: one email to the group, the sender copied, so everyone can
  // reply all on the same thread. Untick anyone it isn't for.
  function groupMailHtml(p) {
    if (!p.members.length) return "";
    const d = mailDraft[p.id] || {}, off = d.off || new Set();
    const sent = (p.week7 && p.week7.messages) || [];
    return `<div class="bc-notes bc-mail"><div class="bc-pj-sub">Email the group</div>
      <p class="bc-hint" style="margin:2px 0 6px;">One email with everyone ticked on it and you on Cc, so anyone can reply all, for example to sort out where to meet.</p>
      <div class="bc-mail-to">${p.members.map((m) => `<label><input type="checkbox" data-mail-to="${esc(p.id)}" value="${esc(m.uid)}"${off.has(m.uid) ? "" : " checked"}> ${esc(m.name)}</label>`).join("")}</div>
      <input class="msp-input" data-mail-subject="${esc(p.id)}" maxlength="150" placeholder="Subject (default: Bootcamp group: ${esc(p.name)})" aria-label="Subject" value="${esc(d.subject || "")}">
      <textarea class="msp-input" data-mail-body="${esc(p.id)}" maxlength="5000" rows="4" placeholder="Your message" aria-label="Message">${esc(d.body || "")}</textarea>
      <div class="bc-w7-book"><button class="btn primary" data-pj="mail" data-id="${esc(p.id)}">Send email</button></div>
      ${sent.length ? `<div class="bc-mail-sent">${sent.slice().reverse().map((m) => `<div class="bc-meta">${esc(when(m.at))} · ${esc(m.by_name)}: “${esc(m.subject)}” to ${esc((m.to || []).join(", "))}</div>`).join("")}</div>` : ""}
    </div>`;
  }
  let w7SaveTimer = null;
  const ms = (iso) => Date.parse(iso);

  function w7Counts(p) {
    const counts = new Map();
    for (const [key, names] of Object.entries(p.week7.availability.who || {})) counts.set(ms(key), names);
    return counts;
  }

  function w7Grid(p, mode) {
    const days = window.AlphaAvailability.buildDays(window.AlphaAvailability.GROUP_WINDOW);
    if (!days.length) return '<p class="bc-empty">Week 7 has passed.</p>';
    const counts = w7Counts(p), size = p.week7.availability.size || 1;
    const mine = w7Mine[p.id], picked = w7Pick[p.id];
    let html = '<div class="aval-wrap"><table class="aval-grid"><thead><tr><th class="aval-daylabel">Day</th>';
    days[0].slots.forEach((sl) => { html += `<th>${esc(sl.label)}</th>`; });
    html += "</tr></thead><tbody>";
    for (const day of days) {
      html += `<tr><td class="aval-daylabel">${esc(day.label)}</td>`;
      for (const sl of day.slots) {
        const names = counts.get(sl.ts) || [];
        const n = names.length;
        const heat = n ? `background: rgba(27, 117, 188, ${0.12 + 0.6 * n / size});` : "";
        const cls = [mode === "member" && mine && mine.has(sl.ts) ? "is-selected" : "",
                     n && n === size && size > 1 ? "is-all" : "", picked === sl.ts ? "is-picked" : ""].join(" ");
        const tip = `${day.label}, ${sl.label}${n ? ` · free: ${names.join(", ")}` : ""}`;
        html += `<td><button type="button" class="aval-cell-btn ${cls}" data-w7="${mode}" data-id="${esc(p.id)}" data-ts="${sl.ts}"
          style="${mode === "member" && mine && mine.has(sl.ts) ? "" : heat}" title="${esc(tip)}" aria-label="${esc(tip)}">${n ? n : ""}</button></td>`;
      }
      html += "</tr>";
    }
    return html + "</tbody></table></div>";
  }

  function w7Status(p) {
    const a = p.week7.availability;
    return `${a.filled.length} of ${a.size} have marked their times${a.missing.length ? ` · waiting on ${esc(a.missing.join(", "))}` : ""}`;
  }

  function w7Booked(b) {
    return `<div class="bc-w7-booked"><strong>Check-in booked: ${esc(b.label)}</strong> (30 min) with ${esc(b.analyst_name)}
      ${b.meet_link ? `<br>Google Meet: <a href="${esc(b.meet_link)}" target="_blank" rel="noopener">${esc(b.meet_link)}</a>` : ""}
      ${b.message ? `<br><span class="msp-muted">“${esc(b.message)}”</span>` : ""}</div>`;
  }

  function w7MemberHtml(p) {
    if (!p.week7) return "";
    if (!w7Mine[p.id]) w7Mine[p.id] = new Set((p.week7.mine || []).map(ms));
    const b = p.week7.booked;
    return `<div class="bc-w7"><div class="bc-pj-sub">Week 7 check-in · 22–28 November</div>
      ${b ? w7Booked(b) : `<p class="bc-hint">Click the half hours you're free (London time). The number in each slot is how many
        of your group are free then; an Analyst picks one and the whole group gets an invite. <span id="w7Saved-${esc(p.id)}"></span></p>
        ${w7Grid(p, "member")}<div class="bc-w7-key">${w7Status(p)} · green: you · outlined: everyone free</div>`}</div>`;
  }

  function w7AnalystHtml(p) {
    if (!p.week7) return "";
    const b = p.week7.booked, picked = w7Pick[p.id];
    const me = (pj.analysts || []).some((a) => a.id === pj.me) ? pj.me : "";
    const notes = p.week7.notes;                 // only sent to admins
    return `<div class="bc-w7"><div class="bc-pj-sub">Week 7 check-in · 22–28 November</div>
      ${b ? w7Booked(b) : ""}
      <div class="bc-w7-key">${w7Status(p)}. Numbers are how many are free; outlined: the whole group. Click a slot to pick it.</div>
      ${w7Grid(p, "analyst")}
      <div class="bc-w7-book">
        <span class="bc-meta">${picked ? `Picked: ${esc(new Date(picked).toLocaleString("en-GB", { timeZone: "Europe/London", weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }))}` : "Pick a slot above"}</span>
        <select class="msp-input" id="w7Analyst-${esc(p.id)}" aria-label="Analyst taking the check-in">${(pj.analysts || []).map((a) =>
          `<option value="${esc(a.id)}"${(b ? b.analyst_id : me) === a.id ? " selected" : ""}>${esc(a.name)}</option>`).join("")}</select>
        <button class="btn primary" data-pj="w7-book" data-id="${esc(p.id)}" ${picked && p.members.length ? "" : "disabled"}>${b ? "Move check-in" : "Book check-in"}</button>
        ${b ? `<button class="btn ghost" data-pj="w7-cancel" data-id="${esc(p.id)}">Cancel check-in</button>` : ""}
      </div>
      ${notes ? `<div class="bc-notes"><div class="bc-pj-sub">Analyst notes · only admins see these</div>
        ${notes.map((n) => `<div class="bc-note">${linkify(n.text)}<span class="bc-meta">${esc(n.by_name)} · ${esc(when(n.at))}
          ${n.by === pj.me ? ` · <a href="#" data-pj="note-del" data-id="${esc(p.id)}" data-note="${esc(n.id)}">delete</a>` : ""}</span></div>`).join("")
          || '<p class="bc-empty" style="margin:4px 0;">No notes yet.</p>'}
        <div class="bc-w7-book"><input class="msp-input" id="w7Note-${esc(p.id)}" maxlength="2000" placeholder="Add a note on this group" aria-label="Add a note">
          <button class="btn ghost" data-pj="note-add" data-id="${esc(p.id)}">Add note</button></div>
      </div>` : ""}</div>`;
  }

  // Analysts: every booked check-in in one place, soonest first.
  function w7SummaryHtml() {
    if (!pj.can_moderate || !pj.projects.length) return "";
    const booked = pj.projects.filter((p) => p.week7 && p.week7.booked).sort((a, b) => a.week7.booked.when.localeCompare(b.week7.booked.when));
    const waiting = pj.projects.filter((p) => p.week7 && !p.week7.booked && p.members.length);
    return `<div class="card" style="padding:14px 18px;margin-bottom:18px;"><h3 style="margin:0 0 6px;">Week 7 check-ins</h3>
      ${booked.length ? `<table class="bc-checkins" style="width:100%;border-collapse:collapse;"><thead><tr><th>When</th><th>Group</th><th>With</th><th>Meet</th></tr></thead><tbody>
        ${booked.map((p) => { const b = p.week7.booked; return `<tr class="${b.analyst_id === pj.me ? "is-mine" : ""}"><td>${esc(b.label)}</td><td>${esc(p.name)}</td>
          <td>${esc(b.analyst_name)}${b.analyst_id === pj.me ? " (you)" : ""}</td><td>${b.meet_link ? `<a href="${esc(b.meet_link)}" target="_blank" rel="noopener">join</a>` : "—"}</td></tr>`; }).join("")}
        </tbody></table>` : '<p class="bc-empty" style="margin:0;">None booked yet.</p>'}
      ${waiting.length ? `<p class="bc-hint" style="margin-top:8px;">Not booked yet: ${waiting.map((p) => esc(p.name)).join(", ")}</p>` : ""}</div>`;
  }

  // Analysts organising the groups: everything the person running a group
  // can do, plus putting people in, moving them between groups, taking them
  // out, and choosing a lead. Groups an Analyst made stay even when empty.
  const groupOptions = (exceptId, placeholder) => `<option value="">${esc(placeholder)}</option>${pj.projects
    .filter((g) => g.id !== exceptId).map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("")}`;

  function managedProjectHtml(p) {
    const edit = pjEditing === p.id;
    const runBy = p.owner ? `run by ${esc(p.owner_name)}` : "run by the Analysts";
    return `<article class="card bc-pj" id="pj-${esc(p.id)}">
      ${edit ? `<div class="bc-form">
          <input class="msp-input" id="pjEditName" maxlength="80" value="${esc(p.name)}" aria-label="Group name">
          <textarea class="msp-input" id="pjEditDesc" maxlength="2000" aria-label="Description">${esc(p.description)}</textarea>
          <div class="bc-actions"><button class="btn primary" data-pj="save" data-id="${esc(p.id)}">Save</button>
            <button class="btn ghost" data-pj="cancel-edit">Cancel</button></div></div>`
        : `<div class="bc-pj-top"><h3>${esc(p.name)}</h3>
            <span class="bc-meta">${p.members.length} member${p.members.length === 1 ? "" : "s"} · ${runBy}${p.managed ? " · made by an Analyst" : ""}</span></div>
          ${p.description ? `<p class="bc-pj-desc">${linkify(p.description)}</p>` : ""}`}
      <div class="bc-pj-code"><strong>${esc(p.code)}</strong>
        <span>Join code. Anyone in the Bootcamp who enters it joins this group straight away.</span>
        <button class="btn ghost" data-pj="copy" data-code="${esc(p.code)}">Copy</button>
        <button class="btn ghost" data-pj="newcode" data-id="${esc(p.id)}" title="The old code stops working">New code</button></div>
      ${(p.requests || []).length ? `<div class="bc-pj-sub">Asking to join</div>${p.requests.map((r) => `
        <div class="bc-pj-req"><div><strong>${esc(r.name)}</strong> · <a href="mailto:${esc(r.email)}">${esc(r.email)}</a></div>
          <button class="btn primary" data-pj="accept" data-id="${esc(p.id)}" data-uid="${esc(r.uid)}">Accept</button>
          <button class="btn ghost" data-pj="decline" data-id="${esc(p.id)}" data-uid="${esc(r.uid)}">Decline</button></div>`).join("")}` : ""}
      <div class="bc-pj-sub">Members</div>
      <div class="bc-pj-members">${p.members.map((m) => `
        <div class="bc-pj-member bc-pj-manage">
          <span>${esc(m.name)}${m.is_owner ? '<span class="bc-pj-lead">lead</span>' : ""}
            ${m.email ? `<br><a href="mailto:${esc(m.email)}">${esc(m.email)}</a>` : ""}</span>
          <span class="bc-pj-tools">
            ${m.is_owner ? "" : `<button class="btn ghost" data-pj="lead" data-id="${esc(p.id)}" data-uid="${esc(m.uid)}">Make lead</button>`}
            ${pj.projects.length > 1 ? `<select class="msp-input bc-pj-select" data-pj-move="${esc(m.uid)}" aria-label="Move ${esc(m.name)} to another group">${groupOptions(p.id, "Move to…")}</select>` : ""}
            <button class="btn ghost" data-pj="unassign" data-id="${esc(p.id)}" data-uid="${esc(m.uid)}" data-name="${esc(m.name)}">Remove</button>
          </span></div>`).join("") || '<p class="bc-empty" style="margin:8px 0;">Nobody yet.</p>'}</div>
      ${(pj.undecided || []).length ? `<select class="msp-input bc-pj-select bc-pj-add" data-pj-add="${esc(p.id)}" aria-label="Add someone to ${esc(p.name)}">
          <option value="">Add someone not in a group…</option>${pj.undecided.map((u) => `<option value="${esc(u.uid)}">${esc(u.name)}</option>`).join("")}</select>` : ""}
      ${submissionHtml(p)}
      ${groupMailHtml(p)}
      ${w7AnalystHtml(p)}
      <div class="bc-pj-actions">
        ${edit ? "" : `<button class="btn ghost" data-pj="edit" data-id="${esc(p.id)}">Edit name and description</button>`}
        <button class="btn ghost" data-pj="remove" data-id="${esc(p.id)}">Remove group</button>
      </div>
    </article>`;
  }

  // Everyone not in a project yet: where people looking for a group, or for
  // teammates, find each other.
  function undecidedHtml() {
    const list = pj.undecided || [];
    return `<h4 class="evt-section-title" style="font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:26px 0 10px;">
        Not in a project yet · ${list.length}</h4>
      ${list.length ? `<div class="card" style="padding:4px 18px;"><div class="bc-pj-members" style="border-top:0;">${list.map((m) => `
        <div class="bc-pj-member"><span>${esc(m.name)}${m.uid === pj.me ? '<span class="bc-pj-lead">you</span>' : ""}</span>
          <span class="bc-pj-tools">${m.email ? `<a href="mailto:${esc(m.email)}">${esc(m.email)}</a>` : '<span class="msp-muted">no email on file</span>'}
          ${pj.can_moderate && pj.projects.length ? `<select class="msp-input bc-pj-select" data-pj-move="${esc(m.uid)}" aria-label="Put ${esc(m.name)} in a group">${groupOptions(null, "Assign to…")}</select>` : ""}</span></div>`).join("")}
        </div></div>` : '<p class="bc-empty">Everyone is in a project.</p>'}`;
  }

  function drawProjects() {
    const mine = pj.projects.filter((p) => p.is_member), others = pj.projects.filter((p) => !p.is_member);
    const start = pj.is_member && !pj.in_project ? `<div class="bc-pj-start">
        <div class="card bc-form"><h3>Start a project</h3>
          <input class="msp-input" id="pjName" maxlength="80" placeholder="Project name (you can change it later)" aria-label="Project name">
          <textarea class="msp-input" id="pjDesc" maxlength="2000" placeholder="What you want to build or research, and who you're looking for" aria-label="Description"></textarea>
          <div class="bc-actions"><button class="btn primary" data-pj="create">Start project</button></div></div>
        <div class="card bc-form"><h3>Have a join code?</h3>
          <input class="msp-input bc-pj-code-in" id="pjCode" maxlength="6" placeholder="CODE" autocomplete="off" aria-label="Join code">
          <div class="bc-actions"><button class="btn primary" data-pj="join">Join</button></div>
          <p class="bc-hint">Ask whoever runs a project for its code, or press Request to join on it below.</p></div>
      </div>` : "";
    const createGroup = pj.can_moderate ? `<div class="card bc-form" style="padding:16px 18px;margin-bottom:18px;">
        <h3 style="margin:0;">Create a group</h3>
        <p class="bc-hint">Analysts only. Then add people to it below, or move them across from other groups.</p>
        <input class="msp-input" id="pjGroupName" maxlength="80" placeholder="Group name, e.g. Group 1: Momentum signals" aria-label="Group name">
        <textarea class="msp-input" id="pjGroupDesc" maxlength="2000" placeholder="What the group is working on (optional)" aria-label="Description"></textarea>
        <div class="bc-actions"><button class="btn primary" data-pj="create-group">Create group</button></div></div>` : "";
    $("#projectsView").innerHTML = `${start}${presentationHtml()}${w7SummaryHtml()}${subSummaryHtml()}${createGroup}${mine.map(myProjectHtml).join("")}
      ${others.length ? `<h4 class="evt-section-title" style="font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:22px 0 10px;">${mine.length ? "Other projects" : pj.can_moderate ? "Groups" : "Projects"}</h4>` : ""}
      ${others.map(pj.can_moderate ? managedProjectHtml : otherProjectHtml).join("")}
      ${!pj.projects.length ? `<p class="bc-empty">No projects yet.${pj.is_member ? " Start the first one above." : ""}</p>` : ""}
      ${undecidedHtml()}`;
  }

  async function loadProjects() {
    try { pj = await api("/bootcamp/projects"); } catch (err) {
      $("#projectsView").innerHTML = `<p class="bc-empty">Couldn't load projects: ${esc(err.message)}</p>`; return;
    }
    drawProjects();
  }

  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-pj]");
    if (!b || !pj) return;
    const act = b.dataset.pj, id = b.dataset.id ? encodeURIComponent(b.dataset.id) : "";
    try {
      if (act === "edit") { pjEditing = b.dataset.id; drawProjects(); return; }
      if (act === "cancel-edit") { pjEditing = null; drawProjects(); return; }
      if (act === "unassign" && !b.dataset.sure) {
        b.dataset.sure = "1"; b.textContent = `Remove ${b.dataset.name}?`;
        setTimeout(() => { if (b.isConnected) { delete b.dataset.sure; b.textContent = "Remove"; } }, 4000);
        return;
      }
      if (act === "leave") { pjLeaving = b.dataset.id; drawProjects(); return; }
      if (act === "leave-no") { pjLeaving = null; drawProjects(); return; }
      if (act === "copy") {
        try { await navigator.clipboard.writeText(b.dataset.code); showMsg("Code copied.", true); }
        catch { showMsg(`The code is ${b.dataset.code}`, true); }
        return;
      }
      if (act === "pres-cancel" && !b.dataset.sure) {
        b.dataset.sure = "1"; b.textContent = `Free ${b.dataset.name}'s slot?`;
        setTimeout(() => { if (b.isConnected) { delete b.dataset.sure; b.textContent = "Free"; } }, 4000);
        return;
      }
      if (act === "sub-rm" && !b.dataset.sure) {
        b.dataset.sure = "1"; b.textContent = `Take off ${b.dataset.name}?`;
        setTimeout(() => { if (b.isConnected) { delete b.dataset.sure; b.textContent = "✕"; } }, 4000);
        return;
      }
      if (act === "remove" && !b.dataset.sure) {
        b.dataset.sure = "1"; b.textContent = "Sure? Click again to remove it for everyone";
        setTimeout(() => { if (b.isConnected) { delete b.dataset.sure; b.textContent = "Remove project"; } }, 4000);
        return;
      }
      b.disabled = true;
      if (act === "create") {
        await send("POST", "/bootcamp/projects", { name: $("#pjName").value, description: $("#pjDesc").value });
        showMsg("Project started. Share its code with the people you want in.", true);
      } else if (act === "join") {
        const d = await send("POST", "/bootcamp/projects/join", { code: $("#pjCode").value });
        showMsg(`You've joined ${d.name || "the project"}.`, true);
      } else if (act === "save") {
        await send("PUT", `/bootcamp/projects/${id}`, { name: $("#pjEditName").value, description: $("#pjEditDesc").value });
        pjEditing = null; showMsg("Saved.", true);
      } else if (act === "newcode") {
        await send("POST", `/bootcamp/projects/${id}/code`); showMsg("New code made. The old one no longer works.", true);
      } else if (act === "request") {
        await send("POST", `/bootcamp/projects/${id}/request`); showMsg("Request sent.", true);
      } else if (act === "unrequest") {
        await send("DELETE", `/bootcamp/projects/${id}/request`);
      } else if (act === "accept" || act === "decline") {
        await send("POST", `/bootcamp/projects/${id}/requests/${encodeURIComponent(b.dataset.uid)}`, { accept: act === "accept" });
      } else if (act === "leave-yes") {
        const d = await send("POST", `/bootcamp/projects/${id}/leave`);
        pjLeaving = null; showMsg(d.removed ? "You've left, and the project has been removed." : "You've left the project.", true);
      } else if (act === "remove") {
        await send("DELETE", `/bootcamp/projects/${id}`); showMsg("Removed.", true);
      } else if (act === "w7-book") {
        const d = await send("POST", `/bootcamp/projects/${id}/checkin`, {
          when: new Date(w7Pick[b.dataset.id]).toISOString(), analyst_id: $(`#w7Analyst-${CSS.escape(b.dataset.id)}`).value });
        delete w7Pick[b.dataset.id];
        showMsg(`Booked for ${d.checkin.label}.${d.emailed ? " The group and the Analyst have their invites." : " (The invite email couldn't be sent.)"}`, d.emailed);
      } else if (act === "w7-cancel") {
        if (!b.dataset.sure) { b.dataset.sure = "1"; b.disabled = false; b.textContent = "Sure? The group will be told"; return; }
        await send("DELETE", `/bootcamp/projects/${id}/checkin`); showMsg("Check-in cancelled and the group told.", true);
      } else if (act === "pres-book") {
        const r = await send("PUT", `/bootcamp/projects/${id}/presentation`, { slot: b.dataset.slot });
        showMsg(`Booked: ${r.slot.day_label}, ${r.slot.time}, ${r.slot.venue}.`, true);
      } else if (act === "pres-cancel") {
        await send("DELETE", `/bootcamp/projects/${id}/presentation`); showMsg("Slot freed.", true);
      } else if (act === "sub-rm") {
        await send("DELETE", `/bootcamp/projects/${id}/submission/files/${encodeURIComponent(b.dataset.file)}`);
        showMsg(`${b.dataset.name} taken off the submission.`, true);
      } else if (act === "sub-note") {
        await send("PUT", `/bootcamp/projects/${id}/submission/note`, { note: subNote[b.dataset.id] !== undefined ? subNote[b.dataset.id]
          : ((pj.projects.find((x) => x.id === b.dataset.id) || {}).submission || {}).note || "" });
        delete subNote[b.dataset.id]; showMsg("Note saved.", true);
      } else if (act === "mail") {
        const d = mailDraft[b.dataset.id] || {}, off = d.off || new Set();
        const p = pj.projects.find((x) => x.id === b.dataset.id);
        const to = p.members.map((m) => m.uid).filter((u) => !off.has(u));
        if (!to.length) { showMsg("Tick at least one member.", false); b.disabled = false; return; }
        if (!(d.body || "").trim()) { showMsg("Write the message first.", false); b.disabled = false; return; }
        const r = await send("POST", `/bootcamp/projects/${id}/message`, { subject: d.subject || "", body: d.body, members: to });
        delete mailDraft[b.dataset.id];
        showMsg(`Sent to ${r.sent_to.join(", ")}${r.cc ? `, with you (${r.cc}) on Cc` : ""}.`, true);
      } else if (act === "note-add") {
        await send("POST", `/bootcamp/projects/${id}/notes`, { text: $(`#w7Note-${CSS.escape(b.dataset.id)}`).value });
      } else if (act === "note-del") {
        e.preventDefault();
        await send("DELETE", `/bootcamp/projects/${id}/notes/${encodeURIComponent(b.dataset.note)}`);
      } else if (act === "create-group") {
        await send("POST", "/bootcamp/projects/groups", { name: $("#pjGroupName").value, description: $("#pjGroupDesc").value });
        showMsg("Group created. Add people to it below.", true);
      } else if (act === "lead") {
        await send("POST", `/bootcamp/projects/${id}/lead`, { uid: b.dataset.uid }); showMsg("Lead changed.", true);
      } else if (act === "unassign") {
        await send("DELETE", `/bootcamp/projects/${id}/members/${encodeURIComponent(b.dataset.uid)}`);
        showMsg(`${b.dataset.name} is out of the group.`, true);
      }
      await loadProjects();
    } catch (err) { showMsg(err.message, false); b.disabled = false; }
  });

  // Week-7 grid clicks: a member toggles their own half hours (saved a
  // moment later); an Analyst picks the slot to book.
  document.addEventListener("click", (e) => {
    const cell = e.target.closest("[data-w7]");
    if (!cell || !pj) return;
    const id = cell.dataset.id, ts = Number(cell.dataset.ts);
    const p = pj.projects.find((x) => x.id === id);
    if (!p) return;
    if (cell.dataset.w7 === "analyst") {
      w7Pick[id] = w7Pick[id] === ts ? undefined : ts;
      drawProjects();
      return;
    }
    const mine = w7Mine[id];
    if (mine.has(ts)) mine.delete(ts); else mine.add(ts);
    // Show the change straight away, counts included, then save.
    const who = p.week7.availability.who, key = Object.keys(who).find((k) => ms(k) === ts) || new Date(ts).toISOString();
    const myName = (p.members.find((m) => m.uid === pj.me) || {}).name || "you";
    who[key] = (who[key] || []).filter((n) => n !== myName).concat(mine.has(ts) ? [myName] : []);
    const filled = p.week7.availability.filled, missing = p.week7.availability.missing;
    if (mine.size && !filled.includes(myName)) { filled.push(myName); missing.splice(missing.indexOf(myName), 1); }
    drawProjects();
    const note = $(`#w7Saved-${CSS.escape(id)}`);
    if (note) note.textContent = "Saving…";
    clearTimeout(w7SaveTimer);
    w7SaveTimer = setTimeout(async () => {
      try {
        await send("PUT", `/bootcamp/projects/${encodeURIComponent(id)}/availability`,
          { slots: [...mine].sort((a, b) => a - b).map((t) => new Date(t).toISOString()) });
        const n = $(`#w7Saved-${CSS.escape(id)}`); if (n) n.textContent = "Saved.";
      } catch (err) { showMsg(err.message, false); }
    }, 600);
  });

  // Analysts' menus: put someone in a group (moving them out of any other),
  // or add someone not yet in one.
  document.addEventListener("change", async (e) => {
    const sel = e.target.closest("[data-pj-move], [data-pj-add]");
    if (!sel || !pj || !sel.value) return;
    const [projectId, uid] = sel.dataset.pjAdd ? [sel.dataset.pjAdd, sel.value] : [sel.value, sel.dataset.pjMove];
    sel.disabled = true;
    try {
      await send("POST", `/bootcamp/projects/${encodeURIComponent(projectId)}/members`, { uid });
      const group = pj.projects.find((g) => g.id === projectId);
      showMsg(`Added to ${group ? group.name : "the group"}.`, true);
      await loadProjects();
    } catch (err) { showMsg(err.message, false); sel.disabled = false; sel.value = ""; }
  });

  // ── Judging (Analysts only) ──────────────────────────────────────────────
  // Each Analyst scores a group once on the team criteria and gives each
  // member a bonus; a person's score is the average over the Analysts who
  // scored their group. Accept / reject is only a flag for now.
  let jd = null;
  const jdOpen = new Set();
  const jdDraft = {};            // group id -> unsaved scores
  const fmt = (n) => n == null ? "—" : (Math.round(n * 100) / 100).toString();
  const RUBRIC_KEYS = ["a", "b", "c", "d", "p"];
  const teamOf = (s) => RUBRIC_KEYS.some((k) => s[k] == null) ? null : s.a + s.b * (1 + s.d) + s.c + s.p;
  const picked = (s) => RUBRIC_KEYS.filter((k) => s[k] != null).length;
  // One member's score on this sheet: an overall score if given, else the rubric.
  const memberScore = (s, uid) => {
    const o = s.overall[uid];
    if (o != null) return o;
    const t = teamOf(s);
    return t == null ? null : t + (s.individual[uid] ?? 0);
  };
  const scoreLabel = (score, overall) => score == null ? "—"
    : overall ? `${fmt(score)} / ${fmt(jd.max_overall)} (overall)` : `${fmt(score)} / ${fmt(jd.max_individual)}`;
  // Why the sheet can't be saved yet, or "" if it can.
  const blocker = (s) => {
    const n = picked(s), overalls = Object.values(s.overall).filter((v) => v != null).length;
    if (n > 0 && n < RUBRIC_KEYS.length) return "Pick all of A–D and P, or clear them and give overall scores.";
    if (n === 0 && !overalls) return "Pick A–D and P, or give an overall score.";
    return "";
  };

  function scoreDraft(g) {
    if (!jdDraft[g.id]) {
      const m = g.mine || {};
      jdDraft[g.id] = { a: m.a ?? null, b: m.b ?? null, c: m.c ?? null, d: m.d ?? null, p: m.p ?? null,
        individual: { ...(m.individual || {}) }, overall: { ...(m.overall || {}) }, comment: m.comment || "" };
    }
    return jdDraft[g.id];
  }

  function seg(values, current, attrs) {
    return `<div class="bc-tabs bc-jd-seg" role="group">${values.map((v) =>
      `<button type="button" class="bc-tab${current === v ? " is-on" : ""}" data-jd="pick" data-v="${v}" ${attrs}
        aria-pressed="${current === v}">${v}</button>`).join("")}</div>`;
  }

  function flagButtons(uid) {
    const r = jd.ranking.find((x) => x.uid === uid) || {};
    if (r.converted) return `<span class="bc-jd-flags"><span class="bc-jd-converted" title="Now an Analyst">Converted</span></span>`;
    const tip = r.decision ? `${r.decision === "accept" ? "Accepted" : "Rejected"} by ${esc(r.decided_by)}. Click again to clear.` : "";
    return `<span class="bc-jd-flags">
      <button type="button" class="bc-jd-flag is-accept${r.decision === "accept" ? " is-on" : ""}" data-jd="flag" data-uid="${esc(uid)}" data-v="accept"
        title="${tip || "Flag to accept"}" aria-pressed="${r.decision === "accept"}">Accept</button>
      <button type="button" class="bc-jd-flag is-reject${r.decision === "reject" ? " is-on" : ""}" data-jd="flag" data-uid="${esc(uid)}" data-v="reject"
        title="${tip || "Flag to reject"}" aria-pressed="${r.decision === "reject"}">Reject</button></span>`;
  }

  // "(85%)" after a name: their attendance so far, or nothing until a session has been marked.
  const attTag = (pct) => pct == null ? "" : ` <span class="bc-jd-att" title="Attendance so far">(${pct}%)</span>`;

  function rankingHtml() {
    const rows = jd.ranking;
    const converted = rows.filter((r) => r.converted).length;
    const undecided = rows.length - converted - jd.counts.accept - jd.counts.reject;
    return `<div class="card bc-jd-head">
        <div class="bc-pj-top"><h3>Ranking</h3>
          <span class="bc-meta">${converted ? `${converted} converted · ` : ""}${jd.counts.accept} accept · ${jd.counts.reject} reject · ${undecided} undecided</span>
          <button class="btn ghost" data-jd="csv" type="button">Download CSV</button></div>
        <p class="bc-hint">Ranked by <strong>Final</strong> (out of 100): ${Math.round(jd.weights.pitch * 100)}% pitch,
          ${Math.round(jd.weights.attendance * 100)}% attendance and ${Math.round(jd.weights.extra * 100)}% extra credit (marked ★).
          Pitch is the average of the scores Analysts gave them, out of ${fmt(jd.max_overall)}. Type a number in
          <strong>Your score</strong> (out of ${fmt(jd.max_overall)}) to score someone directly: it replaces your rubric
          score for them. Accept and reject are flags only: they don't change anyone's account.
          <strong>Converted</strong> means they're an Analyst now.</p>
        <div class="bc-jd-scroll"><table class="bc-jd-rank"><thead><tr>
          <th class="num">#</th><th>Name</th><th class="bc-jd-hide-sm">Group</th>          <th class="num bc-jd-hide-sm">Team</th><th class="num bc-jd-hide-sm">Bonus</th><th class="num">Pitch</th><th class="num">Final</th><th class="num">Your score</th><th>Flag</th>
        </tr></thead><tbody>${rows.map((r) => `
          <tr class="${r.converted ? "is-accept" : r.decision ? `is-${r.decision}` : ""}">
            <td class="num">${r.rank ?? "—"}</td>
            <td>${esc(r.name)}${attTag(r.attendance)}${r.extra ? ' <span class="bc-jd-star" title="Extra credit">★</span>' : ""}</td>
            <td class="bc-jd-hide-sm">${esc(r.project) || '<span class="msp-muted">no group</span>'}</td>
            <td class="num bc-jd-hide-sm">${fmt(r.team)}</td>
            <td class="num bc-jd-hide-sm">${fmt(r.bonus)}</td>
            <td class="num">${fmt(r.score)}</td>
            <td class="num bc-jd-score">${fmt(r.final)}</td>
            <td class="num">${r.project_id ? `<input class="msp-input bc-jd-quick" type="number" min="0" max="${jd.max_overall}" step="0.5"
                inputmode="decimal" data-jd-quick="${esc(r.uid)}" value="${r.my_overall == null ? "" : r.my_overall}" placeholder="/ ${fmt(jd.max_overall)}"
                aria-label="Your overall score for ${esc(r.name)} out of ${fmt(jd.max_overall)}"
                title="Type a score out of ${fmt(jd.max_overall)} and press Enter. It replaces your rubric score for them. Clear it to go back to the rubric.">`
              : '<span class="msp-muted">—</span>'}</td>
            <td>${flagButtons(r.uid)}</td>
          </tr>`).join("")}</tbody></table></div></div>`;
  }

  function memberRowHtml(g, d, m) {
    const e = d.individual[m.uid] ?? 0;
    const o = d.overall[m.uid];
    const score = memberScore(d, m.uid);
    return `<div class="bc-jd-member"><span class="bc-jd-member-name">${esc(m.name)}${attTag(m.attendance)}</span>
      <span class="bc-jd-member-tools">
        <span class="bc-jd-member-label">E</span>${seg(jd.bonus.values, e, `data-id="${esc(g.id)}" data-uid="${esc(m.uid)}"`)}
        <label class="bc-jd-overall"><span class="bc-jd-member-label">or overall</span>
          <input class="msp-input" type="number" min="0" max="${jd.max_overall}" step="0.5" inputmode="decimal"
            data-jd-overall="${esc(g.id)}" data-uid="${esc(m.uid)}" value="${o == null ? "" : o}" placeholder="/ ${fmt(jd.max_overall)}"
            aria-label="Overall score for ${esc(m.name)} out of ${fmt(jd.max_overall)}"></label>
        <span class="bc-jd-member-score" id="jds-${esc(g.id)}-${esc(m.uid)}">${scoreLabel(score, o != null)}</span>
        ${flagButtons(m.uid)}
      </span></div>`;
  }

  function groupHtml(g) {
    const open = jdOpen.has(g.id);
    const d = scoreDraft(g);
    const team = teamOf(d);
    const stop = blocker(d);
    const head = `<button type="button" class="bc-jd-group-top" data-jd="open" data-id="${esc(g.id)}" aria-expanded="${open}">
        <h3>${esc(g.name)}</h3>
        ${g.slot_label ? `<span class="bc-meta">${esc(g.slot_label)}</span>` : '<span class="bc-meta">no slot</span>'}
        <span class="bc-jd-pill${g.mine ? " is-done" : ""}">${g.mine ? "You've scored" : "Not scored by you"}</span>
        <span aria-hidden="true">${open ? "▾" : "▸"}</span></button>`;
    if (!open) return `<article class="card bc-jd-group">${head}</article>`;
    const crit = jd.rubric.map((r) => `
      <div class="bc-jd-crit"><div class="bc-jd-crit-top"><strong>${r.key.toUpperCase()}. ${esc(r.label)}</strong>
        ${seg(r.values, d[r.key], `data-id="${esc(g.id)}" data-k="${r.key}"`)}</div>
        <p class="bc-jd-crit-help">${esc(r.help)}</p></div>`).join("");
    return `<article class="card bc-jd-group">${head}<div class="bc-jd-body">
      ${crit}
      <div class="bc-jd-total"><span>Your team score: <strong>${fmt(team)}</strong> / ${fmt(jd.max_team)}</span>
        <span class="msp-muted">${esc(jd.formula)}</span></div>
      <div class="bc-pj-sub">Members</div>
      <p class="bc-jd-crit-help" style="margin-bottom:4px;"><strong>E. Individual contribution bonus:</strong> ${esc(jd.bonus.help)}
        Or skip the rubric for someone and give an overall score out of ${fmt(jd.max_overall)}: it's used instead of their rubric score.
        Click a picked button again to clear it.</p>
      ${g.members.map((m) => memberRowHtml(g, d, m)).join("")}
      ${(g.notes || []).length ? `<div class="bc-pj-sub" style="margin-top:12px;">Other Analysts' notes</div>
        <ul class="bc-jd-notes">${g.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}
      <label class="bc-pj-sub" for="jdc-${esc(g.id)}" style="display:block;margin-top:12px;">Your notes (every Analyst sees them, without your name)</label>
      <textarea class="msp-input" id="jdc-${esc(g.id)}" data-jd-comment="${esc(g.id)}" maxlength="2000" rows="3"
        placeholder="What stood out, questions from the Q&A…">${esc(d.comment)}</textarea>
      <div class="bc-actions" style="margin-top:10px;">
        <button class="btn primary" data-jd="save" data-id="${esc(g.id)}" ${stop ? "disabled" : ""}>${g.mine ? "Update my scores" : "Save my scores"}</button>
        ${g.mine ? `<button class="btn ghost" data-jd="withdraw" data-id="${esc(g.id)}">Withdraw my scores</button>` : ""}
        <span class="bc-meta" id="jdb-${esc(g.id)}">${esc(stop)}</span>
      </div></div></article>`;
  }

  // Redrawing replaces the boxes, so whatever box you're typing in (and what
  // you've typed so far) is put back afterwards.
  function keepFocus(draw) {
    const el = document.activeElement;
    const key = el && ["jdQuick", "jdOverall", "jdComment"].find((k) => el.dataset && el.dataset[k] != null);
    const saved = key ? { key, id: el.dataset[key], uid: el.dataset.uid || "", value: el.value,
      start: el.selectionStart, end: el.selectionEnd } : null;
    draw();
    if (!saved) return;
    const attr = { jdQuick: "data-jd-quick", jdOverall: "data-jd-overall", jdComment: "data-jd-comment" }[saved.key];
    const sel = `[${attr}="${CSS.escape(saved.id)}"]${saved.uid ? `[data-uid="${CSS.escape(saved.uid)}"]` : ""}`;
    const box = document.querySelector(sel);
    if (!box) return;
    box.value = saved.value;
    box.focus();
    try { if (saved.start != null) box.setSelectionRange(saved.start, saved.end); } catch { /* number inputs */ }
  }

  function drawJudging() { keepFocus(drawJudgingNow); }

  function drawJudgingNow() {
    const scored = jd.groups.filter((g) => g.mine).length;
    $("#judgingView").innerHTML = `<div class="card bc-jd-head"><h3>Mini-project pitch judging</h3>
        <p class="bc-hint">15-minute presentation and 5-minute Q&A. Score each group once on A–D and P, then give each member
          a bonus (E), or give anyone an overall score out of ${fmt(jd.max_overall)} instead. Every Analyst scores
          separately and the scores are averaged. Members can't see any of this.</p>
        <p class="bc-jd-formula">${esc(jd.formula)} · max ${fmt(jd.max_individual)}</p>
        <p class="bc-meta" style="margin:6px 0 0;">You've scored ${scored} of ${jd.groups.length} groups.</p></div>
      ${rankingHtml()}
      <h4 class="evt-section-title" style="font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:22px 0 10px;">
        Groups, in presentation order</h4>
      ${jd.groups.map(groupHtml).join("") || '<p class="bc-empty">No groups yet.</p>'}`;
  }

  // Only the newest answer is drawn: a slow older one can't overwrite it.
  let jdSeq = 0;
  async function loadJudging() {
    if (data && data.judging_locked) {     // Analysts, between Bootcamps: the tab stays, the contents don't
      $("#judgingView").innerHTML = `<div class="card bc-jd-locked" role="note"><h3>🔒 Judging is locked</h3>
        <p class="bc-hint" style="margin:0;">Mini-project judging isn't open right now. It will reopen here for the next Bootcamp.</p></div>`;
      return;
    }
    const seq = ++jdSeq;
    if (jd) drawJudging();                 // what we had, at once, while the fresh copy loads
    let fresh;
    try { fresh = await api("/bootcamp/judging"); } catch (err) {
      if (seq === jdSeq && !jd) $("#judgingView").innerHTML = `<p class="bc-empty">Couldn't load judging: ${esc(err.message)}</p>`;
      else if (seq === jdSeq) showMsg(`Couldn't refresh judging: ${err.message}`, false);
      return;
    }
    if (seq !== jdSeq) return;
    jd = fresh;
    drawJudging();
  }

  function judgingCsv() {
    // A cell starting = + - @ would run as a formula in Excel: a ' in front keeps it text.
    const q = (v) => { let s = String(v == null ? "" : v); if (typeof v === "string" && /^[=+\-@\t\r]/.test(s)) s = "'" + s;
      return `"${s.replace(/"/g, '""')}"`; };
    const lines = [["Rank", "Name", "Email", "Attendance %", "Extra credit", "Group", "Team", "Bonus", "Pitch", "Final", "Flag", "Converted"].join(",")];
    jd.ranking.forEach((r) => lines.push([r.rank, r.name, r.email, r.attendance, r.extra ? "yes" : "", r.project, r.team, r.bonus, r.score, r.final, r.decision, r.converted ? "yes" : ""].map(q).join(",")));
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([lines.join("\n")], { type: "text/csv" }));
    a.download = "bootcamp-ranking.csv";
    a.click();
    URL.revokeObjectURL(a.href);
  }

  // A score typed in the ranking is saved when you leave the box or press Enter.
  document.addEventListener("change", async (e) => {
    const box = e.target.closest("[data-jd-quick]");
    if (!box || !jd) return;
    const uid = box.dataset.jdQuick, raw = box.value.trim();
    const value = raw === "" ? null : Number(raw);
    if (value != null && !(Number.isFinite(value) && value >= 0 && value <= jd.max_overall)) {
      showMsg(`Give a score between 0 and ${jd.max_overall}.`, false); return;
    }
    const row = jd.ranking.find((r) => r.uid === uid);
    if (row && (row.my_overall ?? null) === value) return;          // nothing changed
    const before = row ? row.my_overall : null;
    jdSeq++;                                                          // an older refresh mustn't undo this
    if (row) row.my_overall = value;
    const draft = row && jdDraft[row.project_id];
    if (draft) { if (value == null) delete draft.overall[uid]; else draft.overall[uid] = value; }
    try {
      await send("PUT", `/bootcamp/members/${encodeURIComponent(uid)}/score`, { overall: value });
      showMsg(value == null ? `Cleared your score for ${row ? row.name : "them"}.` : `Saved ${value} for ${row ? row.name : "them"}.`, true);
      loadJudging();                                                  // new averages, in the background
    } catch (err) {
      if (row) row.my_overall = before;
      if (draft) { if (before == null) delete draft.overall[uid]; else draft.overall[uid] = before; }
      showMsg(`Not saved: ${err.message}`, false);
      drawJudging();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.closest("[data-jd-quick]")) e.target.blur();
  });

  document.addEventListener("input", (e) => {
    const ov = e.target.closest("[data-jd-overall]");
    if (ov && jd) {
      const g = jd.groups.find((x) => x.id === ov.dataset.jdOverall);
      if (!g) return;
      const d = scoreDraft(g), raw = ov.value.trim(), uid = ov.dataset.uid;
      const v = raw === "" ? null : Number(raw);
      d.overall[uid] = v != null && Number.isFinite(v) && v >= 0 && v <= jd.max_overall ? v : null;
      if (raw !== "" && d.overall[uid] == null) ov.setCustomValidity(`Between 0 and ${jd.max_overall}`); else ov.setCustomValidity("");
      const score = memberScore(d, uid);
      const out = document.getElementById(`jds-${g.id}-${uid}`);
      if (out) out.textContent = scoreLabel(score, d.overall[uid] != null);
      const stop = blocker(d);
      const btn = document.querySelector(`[data-jd="save"][data-id="${CSS.escape(g.id)}"]`);
      if (btn) btn.disabled = !!stop;
      const why = document.getElementById(`jdb-${g.id}`);
      if (why) why.textContent = stop;
      return;
    }
    const box = e.target.closest("[data-jd-comment]");
    if (box && jd) {
      const g = jd.groups.find((x) => x.id === box.dataset.jdComment);
      if (g) scoreDraft(g).comment = box.value;
    }
  });

  document.addEventListener("click", async (e) => {
    const b = e.target.closest("[data-jd]");
    if (!b || !jd) return;
    const act = b.dataset.jd, gid = b.dataset.id;
    const g = gid ? jd.groups.find((x) => x.id === gid) : null;
    if (act === "open") { jdOpen.has(gid) ? jdOpen.delete(gid) : jdOpen.add(gid); drawJudging(); return; }
    if (act === "csv") { judgingCsv(); return; }
    if (act === "pick" && g) {
      const d = scoreDraft(g), v = Number(b.dataset.v);
      if (b.dataset.uid) d.individual[b.dataset.uid] = d.individual[b.dataset.uid] === v ? 0 : v;
      else d[b.dataset.k] = d[b.dataset.k] === v ? null : v;
      drawJudging();
      return;
    }
    try {
      if (act === "save" && g) {
        const d = scoreDraft(g);
        b.disabled = true;
        const individual = {}, overall = {};
        g.members.forEach((m) => {
          individual[m.uid] = d.individual[m.uid] ?? 0;
          if (d.overall[m.uid] != null) overall[m.uid] = d.overall[m.uid];
        });
        await send("PUT", `/bootcamp/projects/${encodeURIComponent(gid)}/score`,
          { a: d.a, b: d.b, c: d.c, d: d.d, p: d.p, individual, overall, comment: d.comment });
        delete jdDraft[gid];
        showMsg(`Saved your scores for ${g.name}.`, true);
        await loadJudging();
      } else if (act === "withdraw" && g) {
        if (!confirm(`Take your scores for ${g.name} out of the averages?`)) return;
        await api(`/bootcamp/projects/${encodeURIComponent(gid)}/score`, { method: "DELETE" });
        delete jdDraft[gid];
        showMsg(`Withdrew your scores for ${g.name}.`, true);
        await loadJudging();
      } else if (act === "flag") {
        const row = jd.ranking.find((r) => r.uid === b.dataset.uid);
        if (!row) return;
        const before = { decision: row.decision, decided_by: row.decided_by };
        const next = row.decision === b.dataset.v ? null : b.dataset.v;
        const recount = () => { jd.counts = { accept: 0, reject: 0 }; jd.ranking.forEach((r) => { if (r.decision && !r.converted) jd.counts[r.decision] += 1; }); };
        jdSeq++;                                                      // an older refresh mustn't undo this
        row.decision = next;                                          // shows at once
        recount();
        drawJudging();
        try {
          const res = await send("PUT", `/bootcamp/decisions/${encodeURIComponent(row.uid)}`, { decision: next });
          row.decided_by = res.by_name || "";
          drawJudging();
        } catch (err) {
          Object.assign(row, before);
          recount();
          drawJudging();
          throw err;
        }
      }
    } catch (err) { showMsg(err.message, false); b.disabled = false; }
  });

  // Posts / Attendance / Group projects, remembered in the address.
  const VIEWS = { posts: "#postsView", attendance: "#attendanceView", projects: "#projectsView", judging: "#judgingView" };
  function showView(view) {
    for (const [name, sel] of Object.entries(VIEWS)) $(sel).classList.toggle("hidden", name !== view);
    document.querySelectorAll("#mainTabs [data-view]").forEach((b) => {
      b.classList.toggle("is-on", b.dataset.view === view); b.setAttribute("aria-selected", b.dataset.view === view ? "true" : "false");
    });
    if (view === "attendance") loadAttendance();
    if (view === "projects") loadProjects();
    if (view === "judging") loadJudging();
    history.replaceState(null, "", view === "posts" ? location.pathname : `#${view}`);
  }
  document.querySelectorAll("#mainTabs [data-view]").forEach((b) => b.addEventListener("click", () => showView(b.dataset.view)));

  // ── Load ─────────────────────────────────────────────────────────────────
  async function load() {
    try {
      data = await api("/bootcamp/posts");
    } catch (err) {
      $("#feed").innerHTML = "";
      const box = $("#denied");
      box.classList.remove("hidden");
      box.innerHTML = err.status === 401
        ? `<p>Log in to see the Bootcamp page.</p><a class="btn primary" href="/login?next=/bootcamp">Log in</a>`
        : err.status === 403
          ? `<p>This page is for Quant Bootcamp members and the Analysts who run it.</p>
             <a class="btn" href="/apply">About the Bootcamp</a>`
          : `<p>Couldn't load the page: ${esc(err.message)}</p>`;
      return;
    }
    $("#composer").classList.toggle("hidden", !data.can_edit);
    if (data.can_edit) $("#newEmailLabel").textContent = `Also email it to the Bootcamp (${data.member_count} member${data.member_count === 1 ? "" : "s"})`;
    if (data.can_edit) $("#lede").textContent = "Post lectures and announcements for the Bootcamp. Members see them here and can download the materials.";
    drawNext();
    drawFeed();
    $("#judgingTab").classList.toggle("hidden", !data.can_judge);
    const past = $("#pastBootcamps");
    if (past) {
      past.classList.toggle("hidden", !(data.past || []).length);
      past.innerHTML = (data.past || []).length ? `<span class="msp-muted">Past Bootcamps (admins only):</span> ${
        data.past.map((a) => `<a href="${esc(a.url)}">${esc(a.title)}</a>`).join(" · ")}` : "";
    }
    $("#mainTabs").classList.remove("hidden");
    const hash = location.hash.slice(1);
    if (hash in VIEWS && hash !== "posts" && (hash !== "judging" || data.can_edit)) showView(hash);
  }
  load();
})();
