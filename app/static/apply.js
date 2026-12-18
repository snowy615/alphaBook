/* Apply to a quant programme: choose, upload a CV, sit the assessment.
 *
 * The clocks drawn here are cosmetic. The server stamps when the sitting
 * started, when the written section started, and when each question was
 * served, and it is the only clock that decides anything. This file polls
 * the state endpoint once a second to stay in step (and to pick up an
 * expiry the candidate's own client missed — a closed tab, a stalled
 * request), and runs a local 250ms ticker so the numbers on screen count
 * down smoothly between polls.
 *
 * Two rules shape the rendering: never redraw a section while the candidate
 * is typing into it (only the clock text is refreshed in place), and always
 * fire one auto-submit of whatever is currently typed when the local clock
 * reaches zero — the server decides whether that arrived in time.
 */
(function () {
  "use strict";

  const CFG = window.APPLY || {};
  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  const PROGRAMME_BLURB = {
    "Fundamental Bootcamp":
      "The taught track for fundamental investing: company analysis, valuation and " +
      "stock-picking, with the games on this site as the practical half.",
    "Quant Bootcamp":
      "The taught track: a term of sessions on probability, market making and " +
      "systematic trading, with the games on this site as the practical half.",
    "Fundamental Analyst":
      "The research track for fundamental investing: you pitch and defend your own " +
      "ideas, and go into the CV book firms read.",
    "Quant Analyst":
      "The research track: you run your own ideas, contribute to the fund's " +
      "quant work, and go into the CV book firms read.",
  };

  function mmss(seconds) {
    const s = Math.max(0, Math.ceil(seconds));
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }

  async function api(url, body, method) {
    const opts = { credentials: "include" };
    if (body !== undefined) {
      opts.method = method || "POST";
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(url, opts);
    const txt = await r.text();
    let data = {};
    try { data = txt ? JSON.parse(txt) : {}; } catch { /* non-JSON */ }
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
    flash.t = setTimeout(() => box.classList.add("hidden"), 5000);
  }

  // ── State ──────────────────────────────────────────────────────────────────
  let pollTimer = null;
  let tickTimer = null;
  let drawnKey = "";          // what the DOM currently shows
  let sectionLeft = 0;        // local mirror of the motivation / estimation clock
  let autoFiredKey = "";      // guards against firing the same auto-submit twice
  let busy = false;
  let draftTimer = null;
  let pickedProgramme = null;
  // True from the moment "Apply again" is clicked until a fresh /apply/start
  // actually succeeds. Nothing server-side has changed in between, so the
  // background poll would otherwise redraw straight back to the old decision
  // screen the instant it landed — this tells render() to leave it alone.
  let reapplying = false;

  // ── Progress rail ──────────────────────────────────────────────────────────
  const STEP_ORDER = ["choose", "cv", "oa", "done"];
  const STEP_LABEL = { choose: "Choose a programme", cv: "Event & CV", oa: "Assessment", done: "Submitted" };

  function stepFor(state) {
    if (state.status === "none") return "choose";
    if (state.status === "cv") return "cv";
    if (state.status === "oa_ready" || state.status === "oa_active") return "oa";
    return "done";
  }

  function renderSteps(state) {
    const now = stepFor(state);
    const at = STEP_ORDER.indexOf(now);
    $("#steps").innerHTML = `<ol class="apl-steps">${STEP_ORDER.map((k, i) => {
      const cls = i < at ? "is-done" : (i === at ? "is-now" : "");
      return `<li class="${cls}"><span class="apl-n">${i < at ? "✓" : i + 1}</span>${STEP_LABEL[k]}</li>`;
    }).join("")}</ol>`;
  }

  // ── Screens ────────────────────────────────────────────────────────────────

  function panel(title, body, meta) {
    return `
      <div class="card msp-panel">
        <div class="head">
          <h3>${title}</h3>
          ${meta ? `<span class="msp-muted">${meta}</span>` : ""}
        </div>
        <div class="msp-panel-body">${body}</div>
      </div>`;
  }

  function renderIneligible(state) {
    // An admin visiting /apply has nothing to submit either, but they do
    // have somewhere useful to go — same message a Quant Analyst gets.
    if (state.is_reviewer) { renderAnalyst(state); return; }
    $("#app").innerHTML = panel("Applications are for general accounts", `
      <p class="msp-muted" style="margin-top:0;">
        Your account is set to <strong>${esc(state.membership)}</strong>, so there is
        nothing here to apply for. If that is wrong, change it on your
        <a href="/profile">profile</a> or ask an admin.
      </p>`);
  }

  // Analyst (either track) is the ceiling — nothing left to apply for. The
  // apply page retires itself and points straight at the review page instead
  // of ever showing a stale "accepted" screen. An admin lands here too, so the
  // heading says what they actually are rather than assuming Quant Analyst.
  function renderAnalyst(state) {
    const membership = (state && state.membership) || "";
    let title = "You're already an Analyst";
    let why = "you're already at the top of the programme";
    if (membership === "Quant Analyst") title = "You're a Quant Analyst";
    else if (membership !== "Fundamental Analyst" && state && state.is_admin) {
      title = "You're an admin";
      why = "admins review applications rather than submit them";
    }
    $("#app").innerHTML = panel(title, `
      <p class="msp-muted" style="margin-top:0;">
        There's nothing left here to apply for — ${why}. Help review this
        round's applicants instead.
      </p>
      <a class="btn primary" href="/apply/admin">Open the review page →</a>`);
  }

  // General public applicants have nothing else on the account vouching for
  // them being a current Oxford student, so they confirm it directly. A
  // General Alpha Fund member has already cleared that bar to get their
  // membership, so there's nothing to re-ask.
  const GENERAL_PUBLIC = "General public";

  function renderChoose(state) {
    cvScreen = null;   // a fresh application starts the CV step with a clean decision
    // Once applications close the page still shows the full setup (the
    // programmes, how it works, the confirmations) so people can see what
    // applying involves, but every control is greyed out and nothing submits.
    const closed = !state.new_applications_open;
    const off = closed ? "disabled" : "";
    const disabled = new Set(state.disabled_programmes || []);
    const options = (state.programmes || []).map((p) => {
      const isDisabled = closed || disabled.has(p);
      return `
      <label class="apl-choice${isDisabled ? " is-disabled" : ""}" data-programme="${esc(p)}">
        <input type="radio" name="programme" value="${esc(p)}" ${isDisabled ? "disabled" : ""}>
        <strong>${esc(p)}</strong>
        <span class="apl-blurb">${esc(PROGRAMME_BLURB[p] || "")}</span>
        ${disabled.has(p) ? '<span class="apl-soon">Applications use a separate form, not currently open on this platform.</span>' : ""}
      </label>`;
    }).join("");

    const isGeneralPublic = state.membership === GENERAL_PUBLIC;
    const categoryBanner = `
      <div class="apl-category">
        Applying as <strong>${esc(state.membership || GENERAL_PUBLIC)}</strong>
        ${isGeneralPublic
          ? "— open to anyone currently studying at the University of Oxford."
          : "— you're already an Alpha Fund member, so there's nothing extra to confirm here."}
      </div>`;

    // An account that signed up with an Oxford address already has one on
    // file; everyone else has to name one, since that is the only address
    // the committee will send updates and a decision to.
    const oxfordField = state.needs_oxford_email ? `
      <div class="field-group" style="margin-top:16px;">
        <label>Your Oxford email</label>
        <input type="email" id="oxfordEmail" ${off} placeholder="you@some-college.ox.ac.uk"
               value="${esc(state.oxford_email || "")}">
        <p class="apl-hint" id="oxfordHint">
          Your account is signed up with ${state.account_email ? esc(state.account_email) : "a non-Oxford address"}.
          Updates about this application, and the decision, go to your Oxford email instead. We'll email it a code to confirm it's yours.
        </p>
      </div>` : "";

    // Only General public applicants need this — a member's eligibility was
    // already established when their membership was granted.
    const studentConfirm = isGeneralPublic ? `
      <label class="apl-ack" style="margin-top:16px;">
        <input type="checkbox" id="confirmOxfordStudent" ${off}>
        <span>I confirm I am currently studying at the University of Oxford. Applications
          from anyone else will not be considered eligible.</span>
      </label>` : "";

    $("#app").innerHTML = panel("Apply to Alpha Fund", `
      ${closed ? `<div class="apl-closed" role="note"><strong>Applications are closed.</strong> New applications
        closed at midnight on Wednesday 14 October. Thank you for your interest in Alpha Fund; we hope to see
        you apply in a future round.</div>` : ""}
      ${categoryBanner}
      ${state.event_signup === "fast_track" ? "" : `<p class="msp-muted" style="margin-top:0;">
        Pick the programme you want. Next, register for the outreach event if you'd like to,
        then put an up-to-date CV on your profile and sit a ${CFG.sessionMinutes}-minute
        assessment. You can start it whenever suits you, but once it starts it runs to the
        end in one sitting.
      </p>`}
      ${state.event_signup === "fast_track" ? `<div class="apl-ticket-note">
        <strong>You're signed up for the CV clinic + Fast-Track</strong> at Quant Outreach. Pick your
        programme below; after that you only need to add your CV and a few details, and your
        application is in. No online assessment.</div>` : ""}
      <div class="apl-one-track" role="note">
        <strong>One track only.</strong> You can apply to either <strong>Quant</strong> or
        <strong>Fundamental</strong>, not both. If you apply to Quant here, don't also apply to
        Fundamental through its separate form.
      </div>
      ${options}
      ${oxfordField}
      <label class="apl-ack" style="margin-top:16px;">
        <input type="checkbox" id="confirmOneTrack" ${off}>
        <span>I understand I can apply to either Quant or Fundamental, not both, and I'm only
          applying to this one.</span>
      </label>
      ${studentConfirm}
      <button class="btn primary" id="applyBtn" style="margin-top:16px;" disabled>${closed ? "Applications are closed" : "Continue"}</button>`, closed ? "Closed" : "");
    if (closed) return;

    function refreshApplyBtn() {
      const okStudent = !isGeneralPublic || $("#confirmOxfordStudent").checked;
      const okTrack = $("#confirmOneTrack").checked;
      $("#applyBtn").disabled = !pickedProgramme || !okStudent || !okTrack;
    }

    $("#app").querySelectorAll(".apl-choice").forEach((el) => {
      if (el.classList.contains("is-disabled")) return;
      el.addEventListener("click", () => {
        pickedProgramme = el.dataset.programme;
        $("#app").querySelectorAll(".apl-choice").forEach((o) => o.classList.remove("is-picked"));
        el.classList.add("is-picked");
        refreshApplyBtn();
      });
    });
    if (isGeneralPublic) {
      $("#confirmOxfordStudent").addEventListener("change", refreshApplyBtn);
    }
    $("#confirmOneTrack").addEventListener("change", refreshApplyBtn);

    $("#applyBtn").addEventListener("click", async (e) => {
      if (!pickedProgramme) return;
      if (!$("#confirmOneTrack").checked) {
        flash("Confirm you're applying to either Quant or Fundamental, not both, to continue.", true);
        return;
      }
      const payload = { programme: pickedProgramme, confirms_one_track: true };
      if (isGeneralPublic) {
        payload.confirms_oxford_student = !!$("#confirmOxfordStudent").checked;
        if (!payload.confirms_oxford_student) {
          flash("Confirm you're currently studying at Oxford to continue.", true);
          return;
        }
      }
      const oxInput = $("#oxfordEmail");
      if (oxInput) {
        const value = oxInput.value.trim();
        if (!/^[^\s@]+@[^\s@]+\.ox\.ac\.uk$|^[^\s@]+@ox\.ac\.uk$/i.test(value)) {
          flash("Enter a valid Oxford email address (ending in ox.ac.uk).", true);
          oxInput.focus();
          return;
        }
        payload.oxford_email = value;
      }
      e.target.disabled = true;
      try {
        await api("/apply/start", payload);
        reapplying = false;   // server state has actually moved now
        await refresh();
      } catch (err) {
        flash(err.message, true);
        e.target.disabled = false;
      }
    });
  }

  // ── Outreach event registration ───────────────────────────────────────────
  // Proving the Oxford email: a 6-digit code was sent to it when the
  // programme was picked (when it isn't the account's own, already-verified
  // email). Nothing further happens until it's entered.
  function renderVerifyEmail(state) {
    $("#app").innerHTML = panel("Confirm your Oxford email", `
      <p class="msp-muted" style="margin-top:0;">
        We've sent a 6-digit code to <strong>${esc(state.oxford_email)}</strong>. Enter it below to
        carry on with your application.
      </p>
      <p class="msp-muted" style="font-size:13px;">
        Oxford's mail filter can hold our emails for a few minutes: check your junk folder and any
        quarantine digest. Any code we've sent you in the last 30 minutes works. If nothing has arrived
        after ten minutes, email <a href="mailto:admin@oxfordalphafund.com">admin@oxfordalphafund.com</a>
        from your Oxford address and we'll confirm it for you.
      </p>
      <div class="field-group">
        <label for="emailCode">Code</label>
        <input type="text" id="emailCode" inputmode="numeric" autocomplete="one-time-code" maxlength="6"
               placeholder="123456" style="max-width:180px;font-size:20px;letter-spacing:4px;">
      </div>
      <div class="btn-row" style="display:flex;gap:10px;flex-wrap:wrap;margin-top:16px;">
        <button class="btn primary" id="emailCodeGo">Confirm</button>
        <button class="btn ghost" id="emailCodeResend">Send a new code</button>
      </div>
      <details style="margin-top:18px;">
        <summary class="apl-hint" style="cursor:pointer;">Wrong address?</summary>
        <div class="field-group" style="margin-top:10px;">
          <label for="emailChange">Your Oxford email</label>
          <input type="email" id="emailChange" placeholder="you@college.ox.ac.uk" value="${esc(state.oxford_email)}">
        </div>
        <button class="btn" id="emailChangeGo" style="margin-top:10px;">Send the code here instead</button>
      </details>`);

    const go = async (btn, fn) => {
      btn.disabled = true;
      try { await fn(); } catch (err) { flash(err.message, true); }
      btn.disabled = false;
    };
    $("#emailCodeGo").addEventListener("click", (e) => go(e.target, async () => {
      await api("/apply/verify-email", { code: $("#emailCode").value.trim() });
      await refresh();
    }));
    $("#emailCode").addEventListener("keydown", (e) => { if (e.key === "Enter") $("#emailCodeGo").click(); });
    // One code a minute: the button counts down rather than erroring, and
    // picks up the server's own "wait Ns" when the page was behind.
    const resendBtn = $("#emailCodeResend");
    const cooldown = (secs) => {
      let left = secs;
      resendBtn.disabled = true;
      const tick = () => {
        if (!resendBtn.isConnected) return;
        resendBtn.textContent = left > 0 ? `Send a new code (${left}s)` : "Send a new code";
        if (left-- > 0) setTimeout(tick, 1000); else resendBtn.disabled = false;
      };
      tick();
    };
    // A code has only just gone out when this screen first shows.
    if (state.email_code_resend_in > 0) cooldown(state.email_code_resend_in);
    resendBtn.addEventListener("click", async () => {
      resendBtn.disabled = true;
      try {
        await api("/apply/resend-email-code", {});
        flash("A new code is on its way. Earlier ones still work too.", false);
        cooldown(60);
      } catch (err) {
        flash(err.message, true);
        const m = /Wait (\d+)s/.exec(err.message || "");
        if (m) cooldown(+m[1]); else resendBtn.disabled = false;
      }
    });
    $("#emailChangeGo").addEventListener("click", (e) => go(e.target, async () => {
      await api("/apply/start", { programme: state.programme, oxford_email: $("#emailChange").value.trim(),
                                  confirms_oxford_student: true });
      await refresh();
      flash("A new code is on its way.", false);
    }));
    $("#emailCode").focus();
  }

  // The first thing shown once a programme is picked, before the CV step —
  // General Attendance, Fast-Track CV Clinic (capped, first-come), or skip
  // straight to the online application. Once chosen it's locked in server
  // side (see /apply/event-ticket), so this screen only ever shows once.
  let pickedTicket = null;

  function renderEventChoice(state) {
    // The choice *is* the sign-up for the Quant Outreach event — the same one
    // as on the events page. If they've already signed up there, it arrives
    // here pre-selected and they can just continue.
    const ev = state.event || {};
    // Once the event has happened there's nothing to attend, and the server
    // refuses both tickets (Fast-Track especially mustn't skip the assessment
    // any more) — so skip the step entirely: record "not attending" and move
    // straight on to the CV.
    if (ev.is_past) {
      $("#app").innerHTML = panel(esc(ev.title || "Quant Outreach"),
        `<p class="msp-muted" style="margin-top:0;">The outreach event has already taken place — continuing to your CV…</p>`);
      api("/apply/event-ticket", { ticket: "none" })
        .then(() => refresh())
        .catch((err) => flash(err.message, true));
      return;
    }
    // Fast-Track is once only: a reapplication after a fast-tracked one (or
    // an application an admin sent back through the assessment) can't use it.
    const fastUsed = !!state.fast_track_used;
    let existing = state.event_signup || null;
    if (fastUsed && existing === "fast_track") existing = null;   // nothing valid to pre-select
    pickedTicket = existing;
    const eventName = ev.title || "Quant Outreach";
    const capacity = state.fast_track_capacity || 50;
    // Sign-ups closed (filled to capacity): only a ticket already held can be
    // kept; "Not attending" always works, so the application can carry on.
    const closed = !!ev.signups_closed;
    const fastFull = (!!state.fast_track_full || closed) && existing !== "fast_track";
    const fastDisabled = fastFull || fastUsed;
    const generalDisabled = closed && !existing;
    const fastNote = fastUsed
      ? "You've already used Fast-Track on an earlier application — it can only be used once."
      : closed ? "The event has filled to capacity." : "Limit reached — no longer available.";
    const placesLine = existing === "fast_track"
      ? "Your place is held."
      : `${state.fast_track_remaining} of ${capacity} places left.`;
    const fastBlurb = fastDisabled
      ? fastNote
      : `Do your CV round in person at the event, with an analyst, in place of the online written ` +
        `questions. After that it's the same interview process as everyone else. ${placesLine}`;
    const TICKET_NAME = { fast_track: "CV clinic + Fast-Track", general: "General attendance" };

    const card = (key, title, blurb, disabled, note) => `
      <label class="apl-choice${disabled ? " is-disabled" : ""}${pickedTicket === key ? " is-picked" : ""}" data-ticket="${key}">
        <input type="radio" name="eventTicket" value="${key}" ${disabled ? "disabled" : ""} ${pickedTicket === key ? "checked" : ""}>
        <strong>${title}</strong>
        <span class="apl-blurb">${esc(blurb)}</span>
        ${disabled && note ? `<span class="apl-soon">${esc(note)}</span>` : ""}
      </label>`;

    $("#app").innerHTML = panel(esc(eventName), `
      <p class="msp-muted" style="margin-top:0;">
        Applying for <strong>${esc(state.programme || "")}</strong>.
        ${ev.when_label ? `The outreach event is on <strong>${esc(ev.when_label)}</strong>${ev.location ? `, at <strong>${esc(ev.location)}</strong>` : ""}. ` : ""}
        Before your CV, let us know whether you'll be there.
      </p>
      ${closed ? `<p class="apl-hint" style="margin:0 0 12px;"><strong>The Quant Outreach event is now full: it has
        filled to capacity.</strong> ${existing ? "Your place is kept." : "Choose Not attending to carry on with your application."}</p>` : ""}
      ${existing ? `<p class="apl-hint" style="margin:0 0 12px;">
        You're already signed up for ${esc(eventName)} — <strong>${esc(TICKET_NAME[existing] || existing)}</strong>.
        Continue with that, or change it below (it changes your event sign-up too).</p>` : ""}
      ${card("fast_track", "Sign up for the CV clinic + Fast-Track", fastBlurb, fastDisabled,
        fastUsed ? "Already used" : closed ? "Full" : "Limit reached — no longer available.")}
      ${card("general", "Attend — general (no Fast-Track)",
        "Come to the presentation and meet the team, then apply online in the usual way, " +
        "including the written assessment.", generalDisabled, "Full")}
      ${card("none", "Not attending",
        "Skip the event and continue to the online application, including the written assessment.", false)}
      <button class="btn primary" id="eventNext" style="margin-top:16px;" ${pickedTicket ? "" : "disabled"}>Continue</button>`);

    $("#app").querySelectorAll(".apl-choice").forEach((el) => {
      if (el.classList.contains("is-disabled")) return;
      el.addEventListener("click", () => {
        pickedTicket = el.dataset.ticket;
        $("#app").querySelectorAll(".apl-choice").forEach((o) => o.classList.remove("is-picked"));
        el.classList.add("is-picked");
        $("#eventNext").disabled = false;
      });
    });

    async function submitTicket(ticket, btn) {
      btn.disabled = true;
      try {
        await api("/apply/event-ticket", { ticket });
        await refresh();
      } catch (err) {
        flash(err.message, true);
        btn.disabled = false;
        if (ticket === "fast_track") await refresh();   // capacity may have just filled — re-check
      }
    }
    $("#eventNext").addEventListener("click", (e) => { if (pickedTicket) submitTicket(pickedTicket, e.target); });
  }

  // Which CV screen is showing, independent of whether a CV happens to be
  // on file at this exact instant — that distinction matters because a
  // first-time upload flips cv_uploaded to true mid-flow, and without a
  // separate flag the next redraw would mistake "just uploaded" for
  // "already had one" and ask a question that was just answered by uploading.
  //   null    — not yet decided; renderCv derives it from whether a CV exists
  //   "first" — no CV existed when this screen opened; show Continue, no Back
  //   "replace" — a CV already existed; uploading auto-confirms, Back cancels
  //   "info"  — CV in hand; collecting college/degree/year/LinkedIn before cv-confirm
  let cvScreen = null;

  // On the CV screens: which event ticket this application is on, especially
  // when it came straight from an events-page sign-up and they never saw the
  // choice step. Fast-Track means this is the last step online.
  function ticketNote(state) {
    if (state.event_ticket === "fast_track") {
      return `<div class="apl-ticket-note"><strong>You're on the CV clinic + Fast-Track</strong> for Quant Outreach.
        Your CV round happens in person at the event, so there's no online assessment: once you confirm
        your CV and details, your application is in. To change your ticket, use the
        <a href="/events">Events</a> page.</div>`;
    }
    if (state.event_ticket === "general") {
      return `<div class="apl-ticket-note">You're signed up for Quant Outreach (general attendance). After
        your CV and details comes the ${CFG.sessionMinutes}-minute online assessment.</div>`;
    }
    return "";
  }

  function renderCv(state) {
    const has = state.cv_uploaded;
    if (cvScreen === "info") { renderCvInfo(state); return; }
    if (cvScreen === "first" || cvScreen === "replace") { renderCvUpload(state, cvScreen); return; }
    if (has) { renderCvAsk(state); return; }
    cvScreen = "first";
    renderCvUpload(state, "first");
  }

  // A CV is already on file: ask outright rather than leaving it to a
  // "Replace" button someone might miss and upload over by accident.
  function renderCvAsk(state) {
    $("#app").innerHTML = panel("Your CV is on file", `
      <p class="msp-muted" style="margin-top:0;">
        Applying for <strong>${esc(state.programme || "")}</strong>. You already have a CV
        on your AlphaBook profile — this is the copy the committee would read.
      </p>
      ${ticketNote(state)}
      <div class="cv-status-banner uploaded"
           style="display:flex;align-items:center;gap:12px;padding:14px 18px;margin-bottom:16px;font-size:14px;font-weight:600;
                  border:1px solid var(--green);color:var(--green);">
        <span>✓</span><span>A CV is on file</span>
      </div>
      <div id="cvPreviewArea"></div>
      <p style="font-size:15px;font-weight:600;margin:20px 0 12px;">Would you like to update it?</p>
      <div class="btn-row" style="display:flex;gap:10px;flex-wrap:wrap;">
        <button class="btn primary" id="cvUpdateYes">Yes, upload a new one</button>
        <button class="btn" id="cvUpdateNo">No, use this one</button>
      </div>`);

    wireCvPreview($("#cvPreviewArea"));

    $("#cvUpdateYes").addEventListener("click", () => { cvScreen = "replace"; renderCvUpload(state, "replace"); });
    $("#cvUpdateNo").addEventListener("click", () => { cvScreen = "info"; renderCvInfo(state); });
  }

  // A small "View CV" toggle that renders the PDF inline, so reading it
  // never means leaving the apply flow — a plain link to open it in a new
  // tab is offered alongside for whoever would rather have that.
  function wireCvPreview(container) {
    container.innerHTML = `
      <div class="btn-row" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:4px;">
        <button class="btn ghost" id="cvToggle">View CV</button>
        <a class="btn ghost" href="/me/cv" target="_blank" rel="noopener">Open in new tab ↗</a>
      </div>
      <div id="cvFrameWrap" style="display:none;margin-top:12px;border:1px solid var(--border);">
        <iframe id="cvFrame" src="" style="width:100%;height:520px;border:none;display:block;"></iframe>
      </div>`;
    const toggle = container.querySelector("#cvToggle");
    const wrap = container.querySelector("#cvFrameWrap");
    const frame = container.querySelector("#cvFrame");
    toggle.addEventListener("click", () => {
      const showing = wrap.style.display !== "none";
      if (showing) {
        wrap.style.display = "none"; frame.src = ""; toggle.textContent = "View CV";
      } else {
        frame.src = "/me/cv?t=" + Date.now();
        wrap.style.display = "block"; toggle.textContent = "Hide CV";
      }
    });
  }

  function renderCvUpload(state, screen) {
    const isReplace = screen === "replace";
    $("#app").innerHTML = panel(isReplace ? "Upload a new CV" : "Upload your CV", `
      <p class="msp-muted" style="margin-top:0;">
        Applying for <strong>${esc(state.programme || "")}</strong>. Put your most
        up-to-date CV on your profile — this is the copy the committee reads, and
        it is the same file that appears everywhere else on your profile.
      </p>
      ${ticketNote(state)}
      <div class="cv-status-banner ${state.cv_uploaded ? "uploaded" : "missing"}"
           style="display:flex;align-items:center;gap:12px;padding:14px 18px;margin-bottom:16px;font-size:14px;font-weight:600;
                  border:1px solid ${state.cv_uploaded ? "var(--green)" : "var(--border)"};color:${state.cv_uploaded ? "var(--green)" : "var(--muted)"};">
        <span>${state.cv_uploaded ? "✓" : "✗"}</span>
        <span id="cvText">${state.cv_uploaded ? "A CV is on file" : "No CV uploaded yet"}</span>
      </div>
      <input type="file" id="cvFile" accept="application/pdf,.pdf" style="display:none">
      <div class="btn-row" style="display:flex;gap:10px;flex-wrap:wrap;">
        <button class="btn" id="pickBtn">${isReplace ? "Choose a replacement PDF" : "Choose PDF"}</button>
        ${isReplace ? '<button class="btn ghost" id="cvBack">Back</button>' : ""}
      </div>
      <p class="apl-hint">PDF only · max 10 MB</p>
      ${isReplace ? "" : `
      <hr class="divider" style="border:none;border-top:1px solid var(--border);margin:22px 0;">
      <button class="btn primary" id="cvNext" ${state.cv_uploaded ? "" : "disabled"}>
        This is my up-to-date CV — continue
      </button>`}`);

    $("#pickBtn").addEventListener("click", () => $("#cvFile").click());
    $("#cvBack")?.addEventListener("click", () => { cvScreen = null; renderCv(state); });
    $("#cvFile").addEventListener("change", async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      if (!file.name.toLowerCase().endsWith(".pdf")) { flash("Only PDF files are accepted", true); return; }
      if (file.size > 10 * 1024 * 1024) { flash("That file is over the 10 MB limit", true); return; }

      $("#pickBtn").disabled = true;
      $("#cvText").textContent = "Uploading…";
      const form = new FormData();
      form.append("file", file);
      try {
        const r = await fetch("/me/cv", { method: "POST", credentials: "include", body: form });
        if (!r.ok) {
          const d = await r.json().catch(() => ({}));
          throw new Error(d.detail || "Upload failed");
        }
        if (isReplace) {
          // They already answered "yes, update it" — the upload itself was
          // the confirmation, so this moves straight to the info step.
          flash("CV updated", false);
          cvScreen = "info";
          renderCvInfo(state);
        } else {
          flash("CV uploaded", false);
          await refresh();   // redraws this same screen with Continue enabled
        }
      } catch (err) {
        flash(err.message, true);
        $("#pickBtn").disabled = false;
        $("#cvText").textContent = "Upload failed";
      }
    });

    $("#cvNext")?.addEventListener("click", () => { cvScreen = "info"; renderCvInfo(state); });
  }

  const OXFORD_COLLEGES = [
    "All Souls", "Balliol", "Blackfriars", "Brasenose", "Campion Hall", "Christ Church",
    "Corpus Christi", "Exeter", "Green Templeton", "Harris Manchester", "Hertford", "Jesus",
    "Keble", "Kellogg", "Lady Margaret Hall", "Linacre", "Lincoln", "Magdalen", "Mansfield",
    "Merton", "New College", "Nuffield", "Oriel", "Pembroke", "Queen's", "Regent's Park",
    "Reuben", "St Anne's", "St Antony's", "St Catherine's", "St Cross", "St Edmund Hall",
    "St Hilda's", "St Hugh's", "St John's", "St Peter's", "St Stephen's House", "Somerville",
    "Trinity", "University College", "Wadham", "Wolfson", "Worcester", "Wycliffe Hall",
  ];

  // The last stop before cv-confirm, whichever ticket they picked — Fast-
  // Track applicants need this exactly as much as anyone else (they're just
  // skipping the written assessment afterward, not this).
  function renderCvInfo(state) {
    const years = state.year_of_study_options || [];
    // A native <select> beats an <input list>+<datalist> combo here — that
    // combo's "dropdown" is really just autocomplete-while-typing, and
    // several browsers (Safari in particular) never show a clickable list
    // for it at all, which is what made the college field look broken.
    const isOtherCollege = !!state.college && !OXFORD_COLLEGES.includes(state.college);
    $("#app").innerHTML = panel("A few details", `
      <p class="msp-muted" style="margin-top:0;">
        Applying for <strong>${esc(state.programme || "")}</strong>.
      </p>
      ${ticketNote(state)}
      <div style="display:flex;gap:12px;flex-wrap:wrap;">
        <div class="field-group" style="flex:1 1 180px;">
          <label>First name</label>
          <input type="text" id="infoFirst" value="${esc(state.first_name || "")}" autocomplete="given-name" maxlength="100">
        </div>
        <div class="field-group" style="flex:1 1 180px;">
          <label>Last name</label>
          <input type="text" id="infoLast" value="${esc(state.last_name || "")}" autocomplete="family-name" maxlength="100">
        </div>
      </div>
      <div class="field-group" style="margin-top:14px;">
        <label>College</label>
        <select id="infoCollege">
          <option value="">Choose one</option>
          ${OXFORD_COLLEGES.map((c) => `<option value="${esc(c)}" ${state.college === c ? "selected" : ""}>${esc(c)}</option>`).join("")}
          <option value="__other__" ${isOtherCollege ? "selected" : ""}>Other (not listed)</option>
        </select>
        <input type="text" id="infoCollegeOther" placeholder="Enter your college" style="margin-top:8px;${isOtherCollege ? "" : "display:none;"}"
               value="${esc(isOtherCollege ? state.college : "")}">
      </div>
      <div class="field-group" style="margin-top:14px;">
        <label>Degree</label>
        <input type="text" id="infoDegree" value="${esc(state.degree || "")}" placeholder="e.g. Computer Science">
      </div>
      <div class="field-group" style="margin-top:14px;">
        <label>Year of study</label>
        <select id="infoYear">
          <option value="">Choose one</option>
          ${years.map((y) => `<option value="${esc(y)}" ${state.year_of_study === y ? "selected" : ""}>${esc(y)}</option>`).join("")}
        </select>
      </div>
      <div class="field-group" style="margin-top:14px;">
        <label>LinkedIn / GitHub (optional)</label>
        <input type="text" id="infoLinkedin" value="${esc(state.linkedin || "")}" placeholder="Link to either or both">
      </div>
      <div class="btn-row" style="display:flex;gap:10px;flex-wrap:wrap;margin-top:20px;">
        <button class="btn primary" id="infoNext">Continue</button>
        <button class="btn ghost" id="infoBack">Back</button>
      </div>`);

    const collegeSelect = $("#infoCollege");
    const collegeOther = $("#infoCollegeOther");
    collegeSelect.addEventListener("change", () => {
      const other = collegeSelect.value === "__other__";
      collegeOther.style.display = other ? "block" : "none";
      if (other) collegeOther.focus();
    });

    $("#infoBack").addEventListener("click", () => { cvScreen = null; renderCv(state); });
    $("#infoNext").addEventListener("click", async (e) => {
      const first_name = $("#infoFirst").value.trim();
      const last_name = $("#infoLast").value.trim();
      const college = collegeSelect.value === "__other__" ? collegeOther.value.trim() : collegeSelect.value;
      const degree = $("#infoDegree").value.trim();
      const year_of_study = $("#infoYear").value;
      if (!first_name || !last_name) {
        flash("Enter your first and last name to continue.", true);
        return;
      }
      if (!college || !degree || !year_of_study) {
        flash("Fill in your college, degree and year of study to continue.", true);
        return;
      }
      e.target.disabled = true;
      try {
        await api("/apply/cv-confirm", { first_name, last_name, college, degree, year_of_study,
                                         linkedin: $("#infoLinkedin").value.trim() });
        cvScreen = null;
        await refresh();
      } catch (err) {
        flash(err.message, true);
        e.target.disabled = false;
      }
    });
  }

  function renderOaGate(state) {
    const r = state.rules || {};
    $("#app").innerHTML = panel("Your assessment is ready", `
      <p class="msp-muted" style="margin-top:0;">
        Applying for <strong>${esc(state.programme || "")}</strong>. Start this whenever
        you like — there is no window and no deadline on the button. But once you
        press it the clock runs to the end whether the tab is open or not, so sit
        down somewhere quiet with ${CFG.sessionMinutes} clear minutes first.
      </p>

      <ul class="apl-rules">
        <li><strong>Two questions, each with its own timer</strong>, one straight after the
            other. One attempt.</li>
        <li><strong>Part one — ${Math.round((r.motivation_seconds || CFG.motivationMinutes * 60) / 60)} minutes.</strong>
            A behavioural question — something you've pursued seriously, and what it taught you.</li>
        <li><strong>Part two — ${Math.round((r.estimation_seconds || CFG.estimationMinutes * 60) / 60)} minutes.</strong>
            An estimation question. Show your reasoning — break the problem into smaller
            pieces you can actually estimate, and combine them.</li>
        <li>Both questions take plain text, and LaTeX if you want to show a formula —
            each has a Preview button to check it renders the way you mean.</li>
        <li>Submitting part one early moves straight to part two; it does not bank the
            leftover time. The clock does not pause, and you cannot go back.</li>
      </ul>

      <div class="apl-warn">
        <strong>No AI, and no outside help.</strong>
        You may not use ChatGPT, Claude, Copilot or any other AI tool, and you may not
        search the web or ask anyone else. We are interested in how you think, not what
        a model outputs.
      </div>

      <ul class="apl-rules">
        <li><strong>Full screen.</strong> The assessment opens in full screen; stay in it
            until you finish. Any time you're not in full screen is recorded.</li>
        <li><strong>Pasting</strong> into your answers is blocked and recorded.</li>
        <li><strong>Leaving the page</strong> or switching tabs is recorded.</li>
        <li><strong>Copying:</strong> you can copy your own writing, but not the questions;
            attempts are recorded. <strong>Screenshots</strong> of the page aren't allowed
            and are recorded where the browser can detect them.</li>
      </ul>
      <p class="apl-hint">All of these are shown to the reviewers alongside your answers.</p>

      <label class="apl-ack" for="ack">
        <input type="checkbox" id="ack">
        <span>I will complete this on my own, in one sitting, without AI or any other help.</span>
      </label>

      <button class="btn primary" id="startOa" disabled>Start the assessment</button>`);

    $("#ack").addEventListener("change", (e) => { $("#startOa").disabled = !e.target.checked; });
    $("#startOa").addEventListener("click", async (e) => {
      e.target.disabled = true;
      enterFullscreen();   // needs the click itself, so before anything async
      try { await api("/apply/oa/start", {}); await refresh(); }
      catch (err) { flash(err.message, true); e.target.disabled = false; }
    });
  }

  // Where the application stands after submission, matching the language
  // used elsewhere ("committee is reviewing", "shortlisted", "decision").
  // Absorbed into one pipeline rather than the apply-flow stepper above,
  // since this tracks what the committee is doing, not what the applicant
  // did to get here.
  function renderReviewSteps(state) {
    const status = state.status;
    const decided = status === "accepted" || status === "rejected";
    const wasShortlisted = status === "shortlisted" || !!state.was_shortlisted;

    const items = [
      { label: "Committee is reviewing", done: status !== "submitted", now: status === "submitted" },
      { label: "Shortlisted for interview", done: wasShortlisted && decided,
        now: status === "shortlisted", skipped: decided && !wasShortlisted },
      { label: decided ? (status === "accepted" ? "Accepted" : "Not taken forward") : "Decision",
        done: decided, now: false },
    ];

    return `<ol class="apl-steps" style="margin-bottom:20px;">${items.map((it, i) => {
      const cls = it.skipped ? "is-skipped" : it.done ? "is-done" : it.now ? "is-now" : "";
      const mark = it.skipped ? "–" : it.done ? "✓" : String(i + 1);
      return `<li class="${cls}"><span class="apl-n">${mark}</span>${esc(it.label)}</li>`;
    }).join("")}</ol>`;
  }

  function fmtLocal(iso) {
    try {
      return new Date(iso).toLocaleString(undefined, {
        weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
      });
    } catch { return iso; }
  }

  // The interview block for a shortlisted applicant: nothing yet, or the
  // scheduled time. There's nothing to confirm: the time came from their own
  // availability, and the interviewer's contact is right there if it changes.
  function renderInterviewBlock(interview) {
    if (!interview) {
      return `<p class="msp-muted">The committee will be in touch to arrange an interview.</p>`;
    }
    const note = interview.message ? `
      <p class="apl-interview-note">A note from ${esc(interview.interviewer_name || "")}:
        &ldquo;${esc(interview.message)}&rdquo;</p>` : "";
    return `
      <div class="apl-interview is-confirmed">
        <p><strong>Interview scheduled</strong> for ${esc(fmtLocal(interview.when))}<br>
           <strong>Interviewer:</strong> ${esc(interview.interviewer_name || "")}
           ${interview.interviewer_email ? `(<a href="mailto:${esc(interview.interviewer_email)}">${esc(interview.interviewer_email)}</a>)` : ""}
        </p>
        ${interview.meet_link ? `<p><a href="${esc(interview.meet_link)}" target="_blank" rel="noopener">Join with Google Meet ↗</a></p>` : ""}
        ${note}
        <p class="msp-muted">The details and a calendar invite are in your email. If you need to change
           the time, contact your interviewer directly.</p>
      </div>`;
  }

  // ── Interview availability (candidate side) ───────────────────────────────
  // A shortlisted candidate clicks every hour, over a fixed window in
  // October, when they could do a 30-minute interview. An analyst picks one
  // of those slots on the admin page to actually schedule it — see
  // availability.js for how both sides compute the same London-time grid.
  let availabilitySelected = null;   // Set of epoch-ms, live while this screen is up
  let availabilitySaveTimer = null;

  function renderAvailabilityGrid(selectedSet) {
    const days = window.AlphaAvailability.buildDays();
    if (!days.length) {
      return `<p class="msp-muted">The scheduling window has closed.</p>`;
    }
    let html = '<div class="aval-wrap"><table class="aval-grid"><thead><tr><th class="aval-daylabel">Day</th>';
    days[0].slots.forEach((s) => { html += `<th>${esc(s.label)}</th>`; });
    html += "</tr></thead><tbody>";
    days.forEach((day) => {
      html += `<tr><td class="aval-daylabel">${esc(day.label)}</td>`;
      day.slots.forEach((slot) => {
        const sel = selectedSet.has(slot.ts) ? " is-selected" : "";
        html += `<td><button type="button" class="aval-cell-btn${sel}" data-ts="${slot.ts}"
                    title="${esc(day.label)}, ${esc(slot.label)}" aria-label="${esc(day.label)}, ${esc(slot.label)}"></button></td>`;
      });
      html += "</tr>";
    });
    html += "</tbody></table></div>";
    return html;
  }

  function wireAvailabilityGrid(container, selectedSet) {
    container.querySelectorAll(".aval-cell-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ts = Number(btn.dataset.ts);
        if (selectedSet.has(ts)) selectedSet.delete(ts); else selectedSet.add(ts);
        btn.classList.toggle("is-selected");
        saveAvailability(selectedSet);
      });
    });
  }

  function saveAvailability(selectedSet) {
    const note = $("#availSavedNote");
    if (note) note.textContent = "Saving…";
    clearTimeout(availabilitySaveTimer);
    availabilitySaveTimer = setTimeout(async () => {
      const slots = Array.from(selectedSet).sort((a, b) => a - b).map((ts) => new Date(ts).toISOString());
      try {
        await api("/apply/availability", { slots });
        const n = $("#availSavedNote");
        if (n) n.textContent = "Saved.";
      } catch (err) {
        flash(err.message, true);
        const n = $("#availSavedNote");
        if (n) n.textContent = "Couldn't save — try again.";
      }
    }, 500);
  }

  // A few seconds of confetti for an offer. Plain canvas, removed when done,
  // and skipped for anyone who has asked their system for reduced motion.
  function confetti() {
    if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const canvas = document.createElement("canvas");
    canvas.style.cssText = "position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:9999";
    document.body.appendChild(canvas);
    const ctx = canvas.getContext("2d");
    const dpr = window.devicePixelRatio || 1;
    const W = canvas.width = innerWidth * dpr, H = canvas.height = innerHeight * dpr;
    const colours = ["#1B75BC", "#35C98B", "#F5B83D", "#E85D75", "#8E6CF0", "#FFFFFF"];
    const bits = Array.from({ length: 160 }, () => ({
      x: W * (0.2 + Math.random() * 0.6), y: H * 0.35,
      vx: (Math.random() - 0.5) * 18 * dpr, vy: (-8 - Math.random() * 14) * dpr,
      w: (6 + Math.random() * 6) * dpr, h: (8 + Math.random() * 8) * dpr,
      r: Math.random() * Math.PI, vr: (Math.random() - 0.5) * 0.4,
      c: colours[Math.floor(Math.random() * colours.length)],
    }));
    const start = performance.now();
    (function frame(now) {
      ctx.clearRect(0, 0, W, H);
      const fade = Math.max(0, 1 - (now - start - 2500) / 1000);
      for (const b of bits) {
        b.vy += 0.45 * dpr; b.vx *= 0.99; b.x += b.vx; b.y += b.vy; b.r += b.vr;
        ctx.save(); ctx.globalAlpha = fade; ctx.translate(b.x, b.y); ctx.rotate(b.r);
        ctx.fillStyle = b.c; ctx.fillRect(-b.w / 2, -b.h / 2, b.w, b.h); ctx.restore();
      }
      if (fade > 0) requestAnimationFrame(frame); else canvas.remove();
    })(start);
  }

  // A confirmed Bootcamp member's page: the next session up top (when,
  // where, what), then all six, each marked done / next as the term goes on.
  function renderBootcamp(state) {
    stopTicking();
    const sched = state.bootcamp_schedule || [];
    const next = sched.find((x) => x.status === "next");
    const row = (x) => `
      <div class="apl-sched-row is-${x.status}">
        <span class="apl-sched-n">${x.number}</span>
        <div class="apl-sched-main">
          <div class="apl-sched-date">${esc(x.date_label)}${x.status === "next" ? ' <span class="apl-sched-tag">Next</span>' : ""}${
            x.status === "done" ? ' <span class="apl-sched-tag is-done">Done</span>' : ""}</div>
          <div class="apl-sched-meta">${esc(x.time_label)} · ${esc(x.venue)}${x.title ? ` · <strong>${esc(x.title)}</strong>` : ""}</div>
        </div>
      </div>`;
    $("#app").innerHTML = panel(`${esc(state.programme || "Quant Bootcamp")}`, `
      <p class="apl-offer-head" style="margin-top:16px;">You're in! &#127881;</p>
      ${next ? `
      <div class="apl-next">
        <div class="apl-next-label">Next session</div>
        <div class="apl-next-when">${esc(next.date_label)}, ${esc(next.time_label)}</div>
        <div class="apl-next-where">${esc(next.venue)}</div>
        ${next.title ? `<div class="apl-next-what">${esc(next.title)}</div>` : ""}
        <div class="apl-next-bring">Bring a laptop and something to take notes with.</div>
      </div>` : `<p>That's all six sessions done. Thank you for taking part!</p>`}
      <h4 class="apl-sched-title">All sessions · Sundays, please come to all six</h4>
      <div class="apl-sched">${sched.map(row).join("")}</div>
      <p class="apl-hint" style="margin-top:14px;">Your membership is active (see your <a href="/profile">profile</a>).</p>
      <a class="btn primary" href="/bootcamp" style="margin-top:8px;">Lectures, materials and announcements</a>
      <a class="btn" href="/" style="margin-top:8px;">Back to the trading floor</a>`);
  }

  function renderDone(state) {
    stopTicking();
    const decided = state.status === "accepted" || state.status === "rejected";
    const shortlisted = state.status === "shortlisted";
    const availabilityLocked = !!state.availability_locked;
    const showAvailability = shortlisted && !availabilityLocked;

    let body;
    const offerOpen = state.status === "accepted" && !state.offer_response;
    const isBootcamp = /Bootcamp/.test(state.programme || "");
    if (state.status === "accepted" && state.offer_response === "declined") {
      body = `<p>You declined your offer for <strong>${esc(state.programme || "")}</strong>. Thank you
             for letting us know, and we hope to see you again. If that was a mistake, please contact us.</p>`;
    } else if (state.status === "accepted" && state.offer_response === "accepted") {
      body = `<p class="apl-offer-head">You're in! &#127881;</p>
             <p>You've accepted your place on <strong>${esc(state.programme || "")}</strong>, and your membership
             is now active (see your <a href="/profile">profile</a>). More information will follow soon.</p>`;
    } else if (state.status === "accepted") {
      body = `<p class="apl-offer-head">Congratulations! &#127881;</p>
             <p>We'd love to have you on <strong>${esc(state.programme || "")}</strong>, and we've emailed you
             the details of your offer. Accept your place below to join.</p>
             ${isBootcamp ? `<p class="apl-hint">The offer is contingent on attending all six Sunday sessions (from
             Week 2) and completing a mini group project and presentation at term's end. If you have a conflicting
             offer, please let us know.</p>` : `<p class="apl-hint">Your role starts this term (Michaelmas), when you can join OAF
             socials and events hosted by our sponsors; the team strategy pitches begin in Hilary Term. If you have a
             conflicting offer, please let us know.</p>`}
             <div style="margin-top:16px;">
               <button class="btn primary" id="offerAccept">Accept my place</button>
               <button class="btn ghost" id="offerDecline" style="margin-left:8px;">Decline</button>
             </div>`;
    } else if (state.status === "rejected") {
      body = `<p>Your application to <strong>${esc(state.programme || "")}</strong> was not
             taken forward this time. You are welcome to keep playing and apply again
             in a future round.</p>`;
    } else if (shortlisted) {
      body = `<p>Your application to <strong>${esc(state.programme || "")}</strong> has been
             <strong style="color:var(--brand);">shortlisted for interview</strong>.</p>
             ${renderInterviewBlock(state.interview)}`;
      if (showAvailability) {
        availabilitySelected = new Set((state.availability || []).map((iso) => new Date(iso).getTime()));
        body += `
          <div style="border-top:1px solid var(--border);margin-top:18px;padding-top:16px;">
            <p class="apl-hint" style="margin:0 0 10px;font-size:13px;">
              <strong style="color:var(--text);">Your availability.</strong> Each box is a
              30-minute interview slot between 7am and 7pm. Click every slot you could make,
              and an analyst will pick one and schedule your interview. You'll get an email
              with the time and the meeting link; there's nothing to confirm.
            </p>
            <div id="availGrid">${renderAvailabilityGrid(availabilitySelected)}</div>
            <p class="apl-hint" id="availSavedNote">Times shown are London time. Saved automatically.</p>
          </div>`;
      } else if (state.interview && state.interview.status === "confirmed") {
        body += `<p class="aval-locked-note">Your interview is scheduled, so availability is locked.</p>`;
      }
    } else if (state.is_fast_tracked) {
      body = `<p>Your application to <strong>${esc(state.programme || "")}</strong> is in. As a
           Fast-Track applicant, your CV round happens in person at the CV clinic at Quant Outreach,
           in place of the online written questions. You'll hear from us after that.</p>`;
    } else {
      body = `<p>Your application to <strong>${esc(state.programme || "")}</strong> is in, and your
           assessment has been submitted. The committee reads your CV and your written answers
           together — nothing else is needed from you.</p>
         <p class="msp-muted">You will not see your own score. That is deliberate: it keeps
           the questions usable for the people applying after you.</p>`;
    }

    // Decided, but still eligible — accepted into Bootcamp with Analyst
    // still open, or rejected and free to try again. Nothing happens
    // automatically; this is the only way back into the choose-programme step.
    const canApplyAgain = decided && state.can_apply_again && state.new_applications_open;
    const againLabel = (state.programmes || []).length === 1
      ? `Apply for ${state.programmes[0]}` : "Apply again";
    const againBtn = canApplyAgain
      ? `<button class="btn ghost" id="applyAgainBtn" style="margin-top:16px;margin-left:10px;">${esc(againLabel)}</button>`
      : "";

    $("#app").innerHTML = panel(decided ? "Decision" : "Application submitted", `
      ${renderReviewSteps(state)}
      <div class="apl-done-tick">✓</div>${body}
      <a class="btn" href="/" style="margin-top:16px;">Back to the trading floor</a>${againBtn}`);

    if (showAvailability) {
      wireAvailabilityGrid($("#availGrid"), availabilitySelected);
    }
    if (offerOpen) {
      confetti();
      const respond = async (response) => {
        if (response === "decline" && !confirm("Decline your place? This can't be undone from here.")) return;
        const buttons = [$("#offerAccept"), $("#offerDecline")];
        buttons.forEach((b) => { b.disabled = true; });
        try {
          await api("/apply/offer", { response });
          if (response === "accept") confetti();
        } catch (err) {
          flash(err.message, true);
          buttons.forEach((b) => { b.disabled = false; });
        }
        await refresh();
      };
      $("#offerAccept").addEventListener("click", () => respond("accept"));
      $("#offerDecline").addEventListener("click", () => respond("decline"));
    }
    if (canApplyAgain) {
      $("#applyAgainBtn").addEventListener("click", () => {
        // Nothing has changed server-side yet, so the background poll needs
        // to be told to leave this screen alone until they actually submit —
        // see the `reapplying` flag.
        reapplying = true;
        renderChoose(state);
      });
    }
  }

  // ── The live assessment ────────────────────────────────────────────────────
  // Both questions are free text, so they share one essay-box template and
  // one submit path — the backend already knows which section is open and
  // saves into it accordingly.

  // A compact cheat-sheet of the LaTeX a candidate is realistically likely
  // to reach for on an estimation question — not exhaustive, just common.
  const LATEX_REFERENCE = [
    ["Fraction", "\\frac{a}{b}"],
    ["Exponent", "x^{2}"],
    ["Subscript", "x_{1}"],
    ["Square root", "\\sqrt{x}"],
    ["Multiply", "a \\times b"],
    ["Divide", "a \\div b"],
    ["Approx. equal", "a \\approx b"],
    ["Sum", "\\sum_{i=1}^{n} x_i"],
    ["Product", "\\prod_{i=1}^{n} x_i"],
    ["Greek letters", "\\pi, \\mu, \\sigma, \\alpha"],
    ["Infinity", "\\infty"],
    ["Less/greater or equal", "a \\leq b,\\ a \\geq b"],
    ["Not equal", "a \\neq b"],
  ];

  function renderLatexReference(id) {
    // The code shown includes the $...$ delimiters, not just the command —
    // typing \times alone (as shown, not wrapped) is exactly why a candidate
    // sees their formula sit there as plain text instead of rendering.
    const rows = LATEX_REFERENCE.map(([label, code]) => `
      <div class="apl-latex-row">
        <div class="apl-latex-label">${esc(label)}</div>
        <div class="apl-latex-code-line">
          <code>$${esc(code)}$</code>
          <span class="apl-latex-eg">$${code}$</span>
        </div>
      </div>`).join("");
    return `
      <div class="apl-latex-ref" id="${id}Ref" style="display:none;">
        <h4>LaTeX reference</h4>
        <p class="apl-hint" style="margin:0 0 10px;">
          Type it exactly as shown, dollar signs included — that's what tells
          Preview where the formula starts and ends.
        </p>
        ${rows}
      </div>`;
  }

  function renderEssayBox(id, opts = {}) {
    const withRef = !!opts.latexRef;
    return `
      <div class="apl-essay-layout">
        <div class="apl-essay-col">
          <textarea class="apl-essay" id="${id}" placeholder="Take a minute to think, then write."
                    spellcheck="true"></textarea>
          <div class="apl-essay-meta">
            <span id="${id}Count">0 words</span>
            <span style="display:flex;gap:8px;">
              ${withRef ? `<button type="button" class="btn ghost apl-preview-btn" id="${id}RefToggle">LaTeX reference</button>` : ""}
              <button type="button" class="btn ghost apl-preview-btn" id="${id}PreviewToggle">Preview</button>
            </span>
          </div>
        </div>
        ${withRef ? renderLatexReference(id) : ""}
      </div>
      <div class="apl-preview" id="${id}Preview" style="display:none;"></div>
      <p class="apl-hint">
        Plain text is fine. For a formula, type LaTeX — <code>$x^2$</code> or
        <code>$$\\sum_i x_i$$</code> — and hit Preview to see how it will render.
        Saved automatically · pasting is disabled.
      </p>`;
  }

  // Renders LaTeX delimited by $...$ / $$...$$ inside otherwise-plain text.
  // textContent first (never innerHTML) so nothing the candidate typed is
  // interpreted as markup — auto-render then finds and replaces just the
  // math spans it recognises.
  function renderMathPreview(container, text) {
    container.textContent = text.trim() ? text : "(nothing written yet)";
    if (!window.renderMathInElement) return;
    try {
      renderMathInElement(container, {
        delimiters: [
          { left: "$$", right: "$$", display: true },
          { left: "$", right: "$", display: false },
        ],
        throwOnError: false,
      });
    } catch { /* a malformed formula just shows as typed */ }
  }

  function wireEssayBox(id, initialText, onInput, opts = {}) {
    const essay = $("#" + id);
    const countEl = $("#" + id + "Count");
    const toggle = $("#" + id + "PreviewToggle");
    const preview = $("#" + id + "Preview");

    essay.value = initialText || "";
    const updateCount = () => {
      const n = essay.value.trim() ? essay.value.trim().split(/\s+/).length : 0;
      countEl.textContent = n + (n === 1 ? " word" : " words");
    };
    updateCount();

    essay.addEventListener("input", () => {
      updateCount();
      onInput();
      if (preview.style.display !== "none") renderMathPreview(preview, essay.value);
    });
    essay.addEventListener("paste", (e) => {
      e.preventDefault();
      flash("Pasting is disabled for this answer — please type it yourself.", true);
      api("/apply/oa/flag", { kind: "paste" }).catch(() => {});
    });
    essay.addEventListener("drop", (e) => e.preventDefault());

    toggle.addEventListener("click", () => {
      const showing = preview.style.display !== "none";
      if (showing) {
        preview.style.display = "none";
        toggle.textContent = "Preview";
      } else {
        renderMathPreview(preview, essay.value);
        preview.style.display = "block";
        toggle.textContent = "Hide preview";
      }
    });

    if (opts.latexRef) {
      const refBtn = $("#" + id + "RefToggle");
      const refPanel = $("#" + id + "Ref");
      // Static content — render its math once rather than on every toggle.
      if (window.renderMathInElement) {
        try {
          renderMathInElement(refPanel, {
            delimiters: [{ left: "$", right: "$", display: false }],
            throwOnError: false,
          });
        } catch { /* the reference sheet still reads fine as raw LaTeX */ }
      }
      refBtn.addEventListener("click", () => {
        const showing = refPanel.style.display !== "none";
        refPanel.style.display = showing ? "none" : "block";
        refBtn.textContent = showing ? "LaTeX reference" : "Hide reference";
      });
    }
    return essay;
  }

  function scheduleDraft() {
    if (draftTimer) return;
    // Autosave, not on every keystroke: the wall clock runs whether the tab is
    // open or not, so a crash mid-answer should cost at most a few seconds of it.
    draftTimer = setTimeout(async () => {
      draftTimer = null;
      const essay = $("#essay");
      if (!essay) return;
      // Say which question this is: if the server clock has moved on since,
      // it must not land in the next question's box.
      try { await api("/apply/oa/written", { text: essay.value, final: false, section: drawnKey }); }
      catch { /* the next autosave or the final submit carries it */ }
    }, 8000);
  }

  async function submitWritten(final) {
    if (busy) return;
    busy = true;
    const btn = $("#essayNext");
    if (btn) btn.disabled = true;
    if (draftTimer) { clearTimeout(draftTimer); draftTimer = null; }
    const essay = $("#essay");
    try {
      // The section matters most here: the zero-second auto-submit of part one
      // often arrives just after a poll has opened part two, and without it
      // the server would take this as part two's final answer.
      await api("/apply/oa/written", { text: essay ? essay.value : "", final: !!final, section: drawnKey });
    } catch { /* the next poll reconciles */ }
    busy = false;
    await refresh();
  }

  function renderMotivation(oa) {
    const w = oa.motivation || {};
    const key = "motivation";
    if (drawnKey !== key) {
      drawnKey = key;
      autoFiredKey = "";
      sectionLeft = w.seconds_left;
      $("#steps").innerHTML = "";
      $("#app").innerHTML = panel("Part one — behavioural", `
        <div class="apl-clocks">
          <span class="apl-clock-main" id="clockMain">${mmss(sectionLeft)}</span>
          <span class="apl-clock-sub">Part 1 of 2</span>
        </div>
        <div class="apl-progress"><span id="bar" style="width:100%"></span></div>
        <p class="apl-q-prompt">${esc(w.prompt || "")}</p>
        ${renderEssayBox("essay")}
        <button class="btn primary" id="essayNext" style="margin-top:14px;">
          Submit and go to part two
        </button>
        <p class="apl-hint">
          Moving on early does not add time to part two — the estimation question
          keeps its own ${CFG.estimationMinutes} minutes either way.
        </p>`, "part one of two");

      wireEssayBox("essay", w.text, scheduleDraft);
      $("#essay").focus();
      $("#essayNext").addEventListener("click", () => submitWritten(true));
      startTicking();
    } else {
      // Only nudge the clocks forward — never touch what they are typing.
      sectionLeft = Math.max(sectionLeft, w.seconds_left);
    }
  }

  function renderEstimation(oa) {
    const w = oa.estimation || {};
    const key = "estimation";
    if (drawnKey !== key) {
      drawnKey = key;
      autoFiredKey = "";
      sectionLeft = w.seconds_left;
      $("#steps").innerHTML = "";
      $("#app").innerHTML = panel("Part two — estimation", `
        <div class="apl-clocks">
          <span class="apl-clock-main" id="clockMain">${mmss(sectionLeft)}</span>
          <span class="apl-clock-sub">Part 2 of 2</span>
        </div>
        <div class="apl-progress"><span id="bar" style="width:100%"></span></div>
        <p class="apl-q-prompt">${esc(w.prompt || "")}</p>
        ${renderEssayBox("essay", { latexRef: true })}
        <button class="btn primary" id="essayNext" style="margin-top:14px;">Submit</button>
        <p class="apl-hint">This is the last question — submitting finishes the assessment.</p>`,
        "part two of two");

      wireEssayBox("essay", w.text, scheduleDraft, { latexRef: true });
      $("#essay").focus();
      $("#essayNext").addEventListener("click", () => submitWritten(true));
      startTicking();
    } else {
      sectionLeft = Math.max(sectionLeft, w.seconds_left);
    }
  }

  // ── Clock ticker ───────────────────────────────────────────────────────────

  function startTicking() {
    stopTicking();
    tickTimer = setInterval(() => {
      sectionLeft = Math.max(0, sectionLeft - 0.25);

      const main = $("#clockMain");
      const bar = $("#bar");
      const inMotivation = drawnKey === "motivation";
      const span = (inMotivation ? CFG.motivationMinutes : CFG.estimationMinutes) * 60;
      const lowThreshold = inMotivation ? 30 : 60;   // more warning on the longer question

      if (main) {
        main.textContent = mmss(sectionLeft);
        main.classList.toggle("is-low", sectionLeft <= lowThreshold);
      }
      if (bar) {
        bar.style.width = Math.max(0, Math.min(100, (sectionLeft / span) * 100)) + "%";
        bar.classList.toggle("is-low", sectionLeft <= lowThreshold);
      }

      if (sectionLeft <= 0 && autoFiredKey !== drawnKey) {
        autoFiredKey = drawnKey;
        submitWritten(true);
      }
    }, 250);
  }

  function stopTicking() {
    if (tickTimer) { clearInterval(tickTimer); tickTimer = null; }
  }

  // ── Polling and dispatch ───────────────────────────────────────────────────

  /* One key per distinct screen. Polling runs every second, so a screen is
   * only rebuilt when its key changes — otherwise a poll landing between two
   * keystrokes would wipe the essay, untick the acknowledgement, or drop the
   * file the candidate just chose. */
  function keyFor(state) {
    if (state.status === "analyst") return "analyst";
    if (!state.eligible && state.status === "none") return "ineligible";
    switch (state.status) {
      case "none": return "choose";
      case "cv":
        if (state.needs_email_code) return "verify-email:" + state.oxford_email;
        if (!state.event_ticket) return "event-choice";
        return "cv:" + (state.cv_uploaded ? "yes" : "no");
      case "oa_ready": return "gate";
      case "oa_active": {
        const oa = state.oa || {};
        if (oa.section === "motivation") return "motivation";
        if (oa.section === "estimation") return "estimation";
        return "oa";
      }
      default: {
        // The interview, the reply to an offer, the programme (a reviewer
        // can move them) and whether availability is open again are folded in,
        // so any of them changing forces a redraw even though the outer
        // application status hasn't moved. Without the offer reply, accepting
        // left the Accept button on screen to be pressed again.
        const iv = state.interview ? `${state.interview.status}@${state.interview.when}` : "none";
        return ["done", state.status, iv, state.offer_response || "", state.programme || "",
                state.availability_locked ? "locked" : "open"].join(":");
      }
    }
  }

  // The closing date that applies to this person: new applications close
  // tonight, applications already started have until midnight tomorrow.
  function setDeadlineNote(state) {
    const el = $("#deadlineNote");
    if (!el) return;
    let html = "";
    // Not for anyone accepted: a closing-date notice above "You're in!" only
    // confuses someone who has just joined.
    const newApp = state.status === "none" || (state.status === "rejected" && state.can_apply_again);
    if (state.status === "analyst" || (!state.eligible && state.status === "none")) html = "";
    else if (state.reopened_until_label && (newApp || state.status === "cv" || state.status === "oa_ready"))
      html = `<strong>Your application has been reopened until ${esc(state.reopened_until_label)}.</strong>
              Please submit it by then.`;
    else if (newApp) html = state.new_applications_open
      ? `<strong>New applications close at ${esc(state.new_close_label)}.</strong>`
      : state.status === "none" ? ""   // the greyed-out programme page carries its own closed notice
      : `<strong>Applications are now closed.</strong> New applications closed at midnight on Wednesday 14 October.`;
    else if (state.status === "cv" || state.status === "oa_ready") html = state.started_applications_open
      ? `<strong>Please submit your application by ${esc(state.started_close_label)}.</strong> Applications not
         submitted by then will be rejected. Applications submitted by then are reviewed as normal.`
      : `<strong>Applications have closed.</strong> Applications closed at midnight on Thursday 15 October, so
         this application can no longer be completed.`;
    el.innerHTML = html;
    el.classList.toggle("hidden", !html);
  }

  function render(state) {
    if (reapplying) return;   // mid "Apply again" — nothing server-side has moved yet
    setDeadlineNote(state);
    const key = keyFor(state);
    const isLive = key === "motivation" || key === "estimation";

    document.body.classList.toggle("oa-live", isLive);
    if (isLive) {
      // These two draw themselves and then tick their own clocks in place.
      const oa = state.oa || {};
      if (oa.section === "motivation") renderMotivation(oa); else renderEstimation(oa);
      syncFullscreen(true);
      return;
    }

    stopTicking();
    syncFullscreen(false);   // takes the banner down once the assessment is over
    // Leave the full screen the assessment asked for, now it's finished.
    if ((drawnKey === "motivation" || drawnKey === "estimation") && inFullscreen() && document.exitFullscreen) {
      document.exitFullscreen().catch(() => {});
    }
    if (key === drawnKey) return;
    drawnKey = key;

    // Neither of these is really "mid-apply-flow", so the choose/CV/
    // assessment/submitted stepper above would just be clutter.
    if (key === "analyst") { $("#steps").innerHTML = ""; renderAnalyst(state); return; }
    if (key === "ineligible") { $("#steps").innerHTML = ""; renderIneligible(state); return; }
    // A confirmed Bootcamp member: their page is the sessions, nothing else.
    if ((state.bootcamp_schedule || []).length) { $("#steps").innerHTML = ""; renderBootcamp(state); return; }

    renderSteps(state);
    switch (state.status) {
      case "none": renderChoose(state); break;
      case "cv":
        if (state.needs_email_code) { renderVerifyEmail(state); break; }
        if (!state.event_ticket) { renderEventChoice(state); break; }
        renderCv(state); break;
      case "oa_ready": renderOaGate(state); break;
      default: renderDone(state);
    }
  }

  function repoll(state) {
    // A second between polls while the clock is running; there is nothing to
    // watch for that closely on the static screens.
    const wanted = state.status === "oa_active" ? 1000 : 5000;
    if (pollTimer && pollTimer.every === wanted) return;
    if (pollTimer) clearInterval(pollTimer.id);
    pollTimer = { every: wanted, id: pollEvery(refresh, wanted) };   // one request at a time (static/poll.js)
  }

  async function refresh() {
    try {
      const state = await api("/apply/state");
      render(state);
      repoll(state);
    } catch (err) {
      // A session that expired mid-visit — genuinely different from a guest
      // who was never signed in, which the outer bootstrap below handles by
      // showing the public intro instead of bouncing straight to /login.
      if (err.status === 401) { window.location.href = "/login?next=/apply"; return; }
      if (err.status === 503 || !err.status) return false;   // busy or offline: poll.js backs off and retries
      flash(err.message, true);
      return false;
    }
  }

  // The public-facing landing view for anyone not signed in — this is the
  // one link worth sharing: it explains the programme and points straight
  // at signing up, rather than bouncing a visitor to a bare login form
  // before they know what they'd be signing up for.
  function renderGuestIntro() {
    $("#steps").innerHTML = "";
    $("#profileLink")?.classList.add("hidden");
    if ($("#userName")) $("#userName").style.display = "none";
    $("#app").innerHTML = panel("Apply to Alpha Fund", `
      <p class="msp-muted" style="margin-top:0;">
        Alpha Fund is Oxford's student-run trading fund. Each year it runs a
        <strong>Quant Bootcamp</strong> — a term of sessions on probability, market
        making and systematic trading — and a <strong>Quant Analyst</strong> track, where
        you run your own ideas and go into the CV book firms read. Both are open to
        current University of Oxford students. Fundamental applications use a separate
        form, not currently open on this platform.
      </p>
      <p class="msp-muted">
        Applying takes an up-to-date CV and a short written assessment — no prior
        trading experience required, just how you think.
      </p>
      ${CFG.newApplicationsOpen
        ? `<div class="apl-deadline"><strong>New applications close at ${esc(CFG.newCloseLabel)}.</strong>
             Already started an application? Log in to finish it.</div>`
        : `<div class="apl-deadline"><strong>Applications are now closed.</strong> New applications closed at
             midnight on Wednesday 14 October. Already started one? Log in to see it.</div>`}
      <div class="btn-row" style="display:flex;gap:10px;flex-wrap:wrap;margin-top:18px;">
        ${CFG.newApplicationsOpen ? `<a class="btn primary" href="/signup">Sign up to apply</a>` : ""}
        <a class="btn" href="/login?next=/apply">Log in</a>
      </div>
      <p class="apl-hint" style="margin-top:18px;">
        Read more about Alpha Fund at
        <a href="https://www.oxfordalphafund.com/" target="_blank" rel="noopener">oxfordalphafund.com ↗</a>.
      </p>`);
  }

  // ── Assessment integrity ───────────────────────────────────────────────────
  // Everything here is counted, not punished: a reviewer sees each number next
  // to the answers and reads it alongside everything else. None of it can be
  // airtight in a browser (a phone camera beats all of it); it records what the
  // page can see and makes the easy shortcuts awkward.
  const isLive = () => drawnKey === "motivation" || drawnKey === "estimation";
  const recordFlag = (kind) => api("/apply/oa/flag", { kind }).catch(() => {});

  // Leaving the page or switching tabs.
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && isLive()) recordFlag("left_page");
  });

  // Full screen: asked for on Start, and a banner with a button whenever
  // they're out of it. Each stretch out of full screen is recorded once.
  // Browsers without the Fullscreen API (iPhone Safari) aren't flagged.
  const fullscreenSupported = () => !!(document.fullscreenEnabled || document.webkitFullscreenEnabled);
  const inFullscreen = () => !!(document.fullscreenElement || document.webkitFullscreenElement);
  let outOfFullscreenRecorded = false;
  function enterFullscreen() {
    const el = document.documentElement;
    const req = el.requestFullscreen || el.webkitRequestFullscreen;
    if (req) { try { const p = req.call(el); if (p && p.catch) p.catch(() => {}); } catch { /* not allowed */ } }
  }
  function syncFullscreen(live) {
    let banner = document.getElementById("oaFsBanner");
    const out = (live === undefined ? isLive() : live) && fullscreenSupported() && !inFullscreen();
    if (!out) {
      outOfFullscreenRecorded = false;
      if (banner) banner.remove();
      return;
    }
    if (!outOfFullscreenRecorded) { outOfFullscreenRecorded = true; recordFlag("not_fullscreen"); }
    if (!banner) {
      banner = document.createElement("div");
      banner.id = "oaFsBanner";
      banner.className = "apl-fs-banner";
      banner.innerHTML = `You're not in full screen. This is recorded.
        <button type="button" class="btn primary">Go full screen</button>`;
      banner.querySelector("button").addEventListener("click", enterFullscreen);
      document.body.appendChild(banner);
    }
  }
  document.addEventListener("fullscreenchange", () => syncFullscreen());
  document.addEventListener("webkitfullscreenchange", () => syncFullscreen());

  // Copying: fine from their own answer box, not from anywhere else (the
  // question). Selecting the question is switched off in CSS too.
  function onCopy(e) {
    if (!isLive()) return;
    const el = document.activeElement;
    if (el && el.tagName === "TEXTAREA") return;
    e.preventDefault();
    flash("Copying the question isn't allowed. This is recorded.", true);
    recordFlag("copy");
  }
  document.addEventListener("copy", onCopy);
  document.addEventListener("cut", onCopy);

  // Screenshots can't be blocked by a web page, but the Print Screen key and
  // (where the browser sees them) the Mac shortcuts are recorded, and the
  // question is blurred whenever the window loses focus, which most
  // screenshot tools cause. Printing the page is blocked in CSS.
  document.addEventListener("keyup", (e) => {
    if (isLive() && e.key === "PrintScreen") {
      recordFlag("screenshot");
      flash("Screenshots aren't allowed. This is recorded.", true);
    }
  });
  document.addEventListener("keydown", (e) => {
    if (isLive() && e.metaKey && e.shiftKey && ["3", "4", "5", "#", "$", "%"].includes(e.key)) {
      recordFlag("screenshot");
      flash("Screenshots aren't allowed. This is recorded.", true);
    }
  });
  window.addEventListener("blur", () => { if (isLive()) document.body.classList.add("apl-obscured"); });
  window.addEventListener("focus", () => document.body.classList.remove("apl-obscured"));

  (async () => {
    try {
      const me = await api("/me");
      const el = $("#userName");
      if (el) el.textContent = me.username || "user";
    } catch (err) {
      if (err.status === 401) { renderGuestIntro(); return; }
    }
    await refresh();   // schedules its own polling from here
  })();
})();
