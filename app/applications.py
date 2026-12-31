"""
Applications to the Bootcamp and Analyst programmes (Fundamental or Quant).
===========================================================================

A general-public or general-member account applies to a programme, puts an
up-to-date CV on their profile, and then sits a written assessment. Every
reviewer (an admin, or any Analyst member) reads and scores the CV and the
writing by hand — nothing here is auto-graded, so the ranking on the review
page is the average of those human scores, not a computed one.

Only the Quant track is currently taking applicants — the Fundamental side
(and the combined "Both" Bootcamp option) is shown on the apply page as
coming next term rather than removed outright; see
:data:`app.membership.DISABLED_PROGRAMMES`.

The shape of the assessment:

* **One sitting, on the server's clock.** ``started_at`` is stamped once and
  the deadline is derived from it, so closing the tab, reloading, or signing
  in on another device does not buy more time. There is no pause and no
  second attempt — the point of "one sitting" is that the window is the same
  for everyone regardless of what they do with it.
* **Two written questions, back to back.** ``MOTIVATION_SECONDS`` on "why do
  you want to join, and why you", then ``ESTIMATION_SECONDS`` on an
  estimation question — pick something large and hard to count exactly (the
  classic example: how many bicycles are in Oxford) and reason your way to a
  number. Submitting the first one early moves straight on to the second
  rather than banking the leftover time, so nobody is rewarded for rushing
  either answer.
* **Plain text or light LaTeX.** Both boxes accept ordinary prose; anyone who
  wants to show a formula can type it in LaTeX (``$x^2$`` or ``$$\\sum...$$``)
  and preview how it will render, on the same page rather than a separate
  tool. The reviewer's copy renders it the same way.
* **No AI.** Said plainly on the gate, acknowledged with a tick before the
  clock starts, and backed by the clock itself: pasting into either answer is
  blocked, and leaving the page is counted — both surfaced to the reviewer as
  signals, never as an automatic disqualification, because a dropped
  connection looks the same as a second monitor.

Everything is resolved on read, the same approach ``interview_oa`` uses: the
state endpoint expires whichever question's own timer has run out, and
finishes the sitting when the last one does. There is no separate overall
clock. A candidate who closes the tab at the buzzer still gets an honest,
un-strandable result.

Results are admin-only. A candidate sees a plain "submitted" screen, never a
score, so applicants can't compare notes on how they were rated.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from openpyxl import Workbook

from app.sheets import text_only
from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, StringConstraints

from app import db as db_module
from app import gcal
from app import mailer
from app import membership as mb
from app import outreach
from app.outreach import (
    EVENT_TICKET_FAST_TRACK, EVENT_TICKET_GENERAL, EVENT_TICKET_NONE, EVENT_TICKETS,
    FAST_TRACK_CAPACITY,
)
from app.admin import require_admin
from app.auth import account_hint, account_link, already_linked_message, application_using_email, current_user
from app.auth import current_user_for_polling
from app.models import User

log = logging.getLogger("uvicorn.error")

router = APIRouter(prefix="/apply", tags=["applications"])
BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

COLLECTION = "applications"

# Where email CTAs point. Defaults to the production domain so a deploy with
# no override still sends usable links; set APP_BASE_URL to override in any
# other environment.
BASE_URL = os.getenv("APP_BASE_URL", "https://alphabook.uk").rstrip("/")

# Oxford addresses are always under this suffix, whatever the college or
# department subdomain — jo@some-college.ox.ac.uk, jo@some-dept.ox.ac.uk,
# jo@admin.ox.ac.uk all match; a lookalike like jo@ox.ac.uk.evil.com does not,
# because the check is anchored to the end of the string.
_OXFORD_SUFFIX = "ox.ac.uk"


def is_oxford_email(addr: Optional[str]) -> bool:
    addr = (addr or "").strip().lower()
    return "@" in addr and (addr == _OXFORD_SUFFIX or addr.endswith("." + _OXFORD_SUFFIX)
                             or addr.endswith("@" + _OXFORD_SUFFIX))


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _valid_oxford_email(addr: Optional[str]) -> bool:
    addr = (addr or "").strip()
    return bool(_EMAIL_RE.match(addr)) and is_oxford_email(addr)


async def require_reviewer(user: User = Depends(current_user)) -> User:
    """
    Anyone who can read the review page and score applicants: admins, and
    every Analyst member (Fundamental or Quant).

    Every decision in :func:`decide` — shortlist, accept, reject — rides on
    this same check. There's no narrower gate on accept even though it
    grants membership: the safeguard is a heavier client-side confirmation
    and the fact that every decision is attributed and visible to every
    reviewer, not a 403.
    """
    if user.is_admin:
        return user
    doc = await db_module.db.collection("users").document(str(user.id)).get()
    data = doc.to_dict() if doc.exists else {}
    if mb.membership_of(data) in mb.ANALYST_MEMBERSHIPS:
        return user
    raise HTTPException(403, "The application review page is open to Analyst members and admins")


# An application from a past cycle is moved to the archive (app/archive.py):
# a frozen copy lives under archives/<key>, and the live record (which is also
# the applicant's own) is marked ``archived: <key>``. Archived applications
# leave the review page, and only admins can open them, there or in the archive.
ARCHIVED = "archived"


def is_archived(application: Optional[Dict[str, Any]]) -> bool:
    return bool((application or {}).get(ARCHIVED))


async def require_live_reviewer(user_id: str, reviewer: User = Depends(require_reviewer)) -> User:
    """require_reviewer, and for an archived application, an admin."""
    if not reviewer.is_admin and is_archived(await _load(user_id)):
        raise HTTPException(403, "That application has been archived. Only admins can open it now.")
    return reviewer


# ── Clocks (seconds) ─────────────────────────────────────────────────────────
# "Motivation" and "estimation" are the historical field/section names —
# kept as-is so existing stored applications (oa.motivation / oa.estimation)
# still read correctly — but the prompts and timings are this cycle's
# behavioural and estimation questions.
MOTIVATION_SECONDS = 5 * 60         # the behavioural question
ESTIMATION_SECONDS = 3 * 60         # the estimation question
# Not a clock: each question has its own timer and nothing else ends the
# sitting. This is only the most time the two can take together, used where
# the copy tells people how long to set aside.
SESSION_SECONDS = MOTIVATION_SECONDS + ESTIMATION_SECONDS  # 480, 8 minutes

# How late a part-one submit may arrive and still be banked into the part-one
# answer once the server clock has already moved on to part two. The browser
# fires its own submit the instant its local clock hits zero, but the
# once-a-second poll often reaches the server first and closes the question;
# the few seconds between the two would otherwise lose everything typed since
# the last autosave. Short enough to buy nobody any real thinking time.
LATE_SUBMIT_GRACE_SECONDS = 5

MOTIVATION_PROMPT = (
    "Tell us about something you have pursued seriously because you were genuinely "
    "interested in it. What did you contribute, how did you stay committed when it "
    "became difficult, and how could that experience help you contribute to Oxford "
    "Alpha Fund? (Aim for around 200 words.)"
)

ESTIMATION_PROMPT = (
    "Estimate how many laptops are currently switched on across the University of Oxford."
)

# Statuses an application moves through, in order. A fast-tracked application
# (see EVENT_TICKET_FAST_TRACK below) skips straight from S_CV to S_SUBMITTED
# — no oa_ready/oa_active in between, since there's no written assessment to sit.
S_CV = "cv"                    # applied; waiting on an up-to-date CV
S_OA_READY = "oa_ready"        # CV on file; assessment not started
S_OA_ACTIVE = "oa_active"      # clock running
S_SUBMITTED = "submitted"      # assessment finished (or fast-tracked), awaiting a decision
S_SHORTLISTED = "shortlisted"  # invited to interview; not yet a final decision
S_ACCEPTED = "accepted"
S_REJECTED = "rejected"

# The outreach event: two ticket types, chosen right after picking a
# programme and before the CV step (see app/outreach.py — the choice is the
# event sign-up itself, shared with the events page). Fast-Track is
# capacity-limited and skips the written assessment entirely — an analyst
# reviews the CV instead (at the clinic, or on the admin page) and the normal
# shortlist/accept/reject decision still applies from there. General
# Attendance and "not attending" both continue through the ordinary
# CV -> assessment flow.

YEAR_OF_STUDY_OPTIONS = ["1st year", "2nd year", "3rd year", "4th year", "Master's", "DPhil / PhD"]

DECIDED = {S_ACCEPTED, S_REJECTED}
# Statuses a reviewer can attach a CV/written score to — once the CV and
# written response actually exist to be read, through to a final decision.
SCORABLE = {S_SUBMITTED, S_SHORTLISTED, S_ACCEPTED, S_REJECTED}

# The CV round is scored against ONLINE_CV_RUBRIC or ONSITE_CV_RUBRIC and
# the interview against INTERVIEW_RUBRIC, all below. SCORE_MAX is the common
# 10-point scale they're both put on for the combined ranking.
SCORE_MIN, SCORE_MAX = 1, 10
NOTE_MAX_CHARS = 2000   # a reviewer's general comments on one applicant

# The CV round, out of 18 either way, in one of two forms. Each criterion is
# scored by picking exactly one option; the CV score is the total. Options
# are listed lowest first, in the order reviewers see them.
#
# * ONLINE_CV_RUBRIC for everyone who applied online: it includes the two
#   written answers.
# * ONSITE_CV_RUBRIC for Fast-Track applicants, whose CV round happens in
#   person at the CV clinic: a quick interview question takes the place of
#   the two written answers.
#
# The criteria from Major down are the same in both.
def _shared_cv_criteria() -> List[Dict[str, Any]]:
    return [
        {"key": "major", "label": "Major", "options": [
            {"points": 0, "label": "Not a relevant major."},
            {"points": 1, "label": "STEM or Economics (e.g. other science, statistics, economics)."},
            {"points": 2, "label": "Mathematics, Computer Science, Physics or Engineering."},
        ]},
        {"key": "stem_achievements", "label": "STEM achievements", "options": [
            {"points": 0, "label": "No notable awards."},
            {"points": 1, "label": "Awards from less well-known competitions, or a non-final national round."},
            {"points": 2, "label": "Final-round national medallist (e.g. national Olympiad final round)."},
            {"points": 3, "label": "International medallist (e.g. IMO, IPhO, IOI, IBO)."},
        ]},
        {"key": "stem_research", "label": "STEM research / technical projects", "options": [
            {"points": 0, "label": "None."},
            {"points": 1, "label": "Scattered or less well-known projects (e.g. small school or coursework projects, "
                                   "hackathons) with limited depth."},
            {"points": 2, "label": "National-level research or a significant technical project without coding "
                                   "(e.g. theoretical research, mathematical modelling, data or policy analysis, "
                                   "experimental work)."},
            {"points": 3, "label": "International or national-level research, or a significant technical project "
                                   "involving coding (e.g. research with code, data-driven projects, machine learning, "
                                   "app or web development, quantitative modelling, algorithmic work)."},
        ]},
        {"key": "market", "label": "Previous market experience", "options": [
            {"points": 0, "label": "None."},
            {"points": 1, "label": "Personal project in finance, but no trading and no internship."},
            {"points": 2, "label": "Either an internship in a relevant area, or personal trading experience."},
            {"points": 3, "label": "Both a relevant internship and personal trading experience."},
        ]},
        {"key": "academic", "label": "Academic performance",
         "hint": "First years: A Level / IB (or equivalent). Years 2+: Prelims result.", "options": [
            {"points": 0, "label": "A Level / IB: below A*AA, or IB below 39. Prelims: below upper 2:1 (USM below 65)."},
            {"points": 1, "label": "A Level / IB: A*AA or A*A*B, or IB 39+. Prelims: upper 2:1 (USM 65+)."},
            {"points": 2, "label": "A Level / IB: A*A*A, or IB 41+. Prelims: first class."},
            {"points": 3, "label": "A Level / IB: A*A*A*, or IB 43+. Prelims: top 10% of year."},
        ]},
    ]


ONLINE_CV_RUBRIC: List[Dict[str, Any]] = [
    {"key": "motivation", "label": "Response to motivation question", "options": [
        {"points": 0, "label": "Very little effort; unclear or irrelevant response."},
        {"points": 1, "label": "Generic response; limited depth or personal insight."},
        {"points": 2, "label": "Insightful and well written, showing genuine motivation and strong personal "
                               "insight (this score is rare)."},
    ]},
    {"key": "fermi", "label": "Response to Fermi question", "options": [
        {"points": 0, "label": "Very short and low effort; little to no reasoning."},
        {"points": 1, "label": "Some reasonable reasoning, but limited depth."},
        {"points": 2, "label": "Insightful and well reasoned, with a clear and thoughtful approach."},
    ]},
    *_shared_cv_criteria(),
]

ONSITE_CV_RUBRIC: List[Dict[str, Any]] = [
    {"key": "quick_question", "label": "Response to quick interview question",
     "hint": "The 4 key aspects: contribution potential, learning potential, commitment level, and interest "
             "in trading / finance.", "options": [
        {"points": 0, "label": "Doesn't address any of the key aspects."},
        {"points": 1, "label": "Clearly addresses 1 of the 4 key aspects."},
        {"points": 2, "label": "Clearly addresses 2 of the 4 key aspects."},
        {"points": 3, "label": "Clearly addresses 3 of the 4 key aspects."},
        {"points": 4, "label": "Clear on their motivations for joining OAF, including contribution potential, "
                               "learning potential, commitment level and interest in trading / finance."},
    ]},
    *_shared_cv_criteria(),
]

# Candidates who meet any one of these are shortlisted for interview straight
# away, without a CV score (see decide: "auto_shortlist").
AUTO_SHORTLIST_REASONS: Dict[str, str] = {
    "prelims_top5": "Top 5% of their year in Prelims (Years 2+)",
    "olympiad_medal": "IMO / IPhO / IOI / ISEF medallist",
    "finance_internship": "Relevant finance internship (including trading firms)",
}


# The interview (the standard rubric): likability, communication, and two
# questions from the question bank, easy then hard, 10 minutes each. Every
# candidate attempts both, with hints only on the fixed schedule in
# INTERVIEW_TIMERS, and each question is scored on how far the candidate
# got within its time. Out of 15 (3 + 2 + 5 + 5), less a CV-project penalty
# of 0 to -5.
def _problem_solving() -> List[Dict[str, Any]]:
    """The levels both questions share, lowest first."""
    return [
        {"points": 0, "label": "Little or no meaningful progress (e.g. no relevant ideas even after some time)."},
        {"points": 1, "label": "Some progress or identifies a relevant idea, but can't develop it far."},
        {"points": 2, "label": "Develops a sensible approach and makes moderate progress, but still significant gaps."},
        {"points": 3, "label": "Makes strong progress and gets close to a complete solution; only minor errors or gaps remain."},
        {"points": 4, "label": "Almost complete solution; only very small mistakes or missing details."},
        {"points": 5, "label": "Fully solves the problem independently within 10 minutes, with correct reasoning."},
    ]


INTERVIEW_RUBRIC: List[Dict[str, Any]] = [
    {"key": "likability", "label": "Likability / easy to work with", "options": [
        {"points": 0, "label": "Poor attitude: dismissive, arrogant, unprofessional, unreceptive, or otherwise difficult to work with."},
        {"points": 1, "label": "Some concerns about attitude or collaboration (e.g. somewhat closed-off, limited engagement), but nothing severe."},
        {"points": 2, "label": "Normal, positive interaction: professional, respectful and easy to work with. This should be the typical score."},
        {"points": 3, "label": "Exceptionally likable, collaborative and receptive; someone you'd particularly want on the team."},
    ]},
    {"key": "communication", "label": "Communication", "options": [
        {"points": 0, "label": "Has significant difficulty articulating thoughts; explanations are unclear or hard to follow."},
        {"points": 1, "label": "Communicates reasoning adequately; generally understandable, but may be somewhat unstructured."},
        {"points": 2, "label": "Exceptionally clear, concise and well structured; makes their thought process easy to follow."},
    ]},
    {"key": "easy", "label": "Problem solving: easy question (10 minutes)", "options": _problem_solving()},
    {"key": "hard", "label": "Problem solving: hard question (10 minutes)", "options": _problem_solving()},
    # A penalty only, any whole number from 0 to -5 at the interviewer's
    # judgement; the labelled points are anchors, the others sit between.
    {"key": "cv_project", "label": "CV project discussion (penalty, 0 to −5)", "scale": True, "options": [
        {"points": 0, "label": "Clearly understands and can explain the project(s) listed on their CV. Minor forgotten details are fine."},
        {"points": -1, "label": "Some gaps or minor inconsistencies, but generally understands what they did and their contribution."},
        {"points": -2, "label": ""},
        {"points": -3, "label": "Materially overstated their contribution, or claimed substantial work they can't adequately explain."},
        {"points": -4, "label": ""},
        {"points": -5, "label": "Clear evidence that a significant claim about the project was fabricated or falsely attributed to themselves."},
    ]},
]
# The interview is out of 15; the CV-project penalty can take up to 5 off.
INTERVIEW_MAX = 15

# The interview's three timed parts, in order, and what's due when. Each
# question is timed from when it has been read out and any clarifying
# questions answered, and stops at 10 minutes whether or not it's finished.
# Hints come only on this schedule, the same for every candidate: each is
# given at its time only if the candidate hasn't yet reached that hint's
# checkpoint (each question in the bank lists Hint 1, Hint 2 and the
# checkpoint each one gets you to), and never earlier, even if asked. The
# scoring view's timer and the interview guide both read this.
def _question_cues(end: str) -> List[Dict[str, Any]]:
    return [
        {"at": 0, "label": "No hints", "detail": "clarifying questions only"},
        {"at": 3 * 60, "label": "Hint 1", "detail": "if they haven't reached Checkpoint 1"},
        {"at": 6 * 60, "label": "Hint 2", "detail": "if they haven't reached Checkpoint 2"},
        {"at": 10 * 60, "label": "Stop", "detail": end},
    ]


INTERVIEW_TIMERS: List[Dict[str, Any]] = [
    {"key": "cv", "button": "Start CV", "label": "CV discussion", "seconds": 8 * 60, "cues": [
        {"at": 0, "label": "CV discussion", "detail": "talk through the projects on their CV"},
        {"at": 8 * 60, "label": "Time", "detail": "move on to the easy question"},
    ]},
    {"key": "easy", "button": "Start easy", "label": "Easy question", "seconds": 10 * 60,
     "cues": _question_cues("move on to the hard question, whatever happened on this one")},
    {"key": "hard", "button": "Start hard", "label": "Hard question", "seconds": 10 * 60,
     "cues": _question_cues("the interview's questions are done")},
]


def _cv_rubric_for(fast_tracked: bool) -> List[Dict[str, Any]]:
    """The rubric this applicant's CV round is scored on: the onsite one for
    Fast-Track (their CV round is in person), the online one otherwise."""
    return ONSITE_CV_RUBRIC if fast_tracked else ONLINE_CV_RUBRIC


def _cv_max(fast_tracked: bool) -> int:
    return sum(max(o["points"] for o in c["options"]) for c in _cv_rubric_for(fast_tracked))

# An interview is scheduled the moment a reviewer picks a time from the
# candidate's availability: there's no confirm step on either side. Both get
# one email with the time, the Meet link and each other's contact, so any
# change is sorted out between them directly (or by scheduling a new time).
# "proposed" and "declined" only appear on interviews from before that.
INTERVIEW_PROPOSED = "proposed"
INTERVIEW_CONFIRMED = "confirmed"
INTERVIEW_DECLINED = "declined"
INTERVIEW_MINUTES = 30   # default slot length for the calendar invite

# The availability grid a shortlisted candidate fills in: a fixed window on
# the calendar, in half-hour London slots (one slot = one interview). Fixed (not anchored to when someone
# was shortlisted) so every viewer — the candidate, and every analyst on the
# admin page — computes exactly the same set of slots regardless of when
# each of them happens to load the page; the only thing that moves it is the
# real calendar date, which advances the same way for everyone. Update the
# two dates below for the next admissions cycle.
AVAILABILITY_WINDOW_START = dt.date(2026, 10, 1)
AVAILABILITY_WINDOW_END = dt.date(2026, 10, 25)     # inclusive
AVAILABILITY_START_HOUR = 7     # London wall-clock, first slot 07:00
AVAILABILITY_END_HOUR = 18      # London wall-clock, last slot 18:30 (ends 19:00)
AVAILABILITY_SLOT_MINUTES = INTERVIEW_MINUTES   # 30: a slot is exactly one interview
AVAILABILITY_MAX_SLOTS = 700    # generous ceiling against a malformed payload
LONDON_TZ = ZoneInfo("Europe/London")


# ── Closing dates ────────────────────────────────────────────────────────────
# New applications close at midnight (UK time) at the end of Wednesday 14
# October; applications already started have until the end of Thursday 15
# October to be submitted. After that nothing can move an application past the
# CV step or start the assessment; anything already submitted is reviewed and
# interviewed as normal. Someone mid-assessment at midnight can still finish.
NEW_APPLICATIONS_CLOSE = dt.datetime(2026, 10, 15, 0, 0, tzinfo=ZoneInfo("Europe/London"))
STARTED_APPLICATIONS_CLOSE = dt.datetime(2026, 10, 16, 0, 0, tzinfo=ZoneInfo("Europe/London"))
NEW_CLOSE_LABEL = "midnight tonight (the end of Wednesday 14 October)"
STARTED_CLOSE_LABEL = "midnight on Thursday 15 October"


# One person at a time can be let back in after the close (told the wrong
# date, codes that never arrived): an admin reopens applications for their
# email address until the end of a given day. Keyed by address rather than
# account so it works before they've even signed up.
EXTENSIONS = "apply_extensions"


async def _extension_until(*emails: Optional[str]) -> Optional[dt.datetime]:
    """The latest date applications were reopened to for any of these addresses."""
    best = None
    if db_module.db is None:
        return None
    for email in {(e or "").strip().lower() for e in emails if e}:
        doc = await db_module.db.collection(EXTENSIONS).document(email).get()
        if doc.exists:
            until = _as_utc((doc.to_dict() or {}).get("until"))
            if until and (best is None or until > best):
                best = until
    return best


def _until_label(until: Optional[dt.datetime]) -> str:
    """"midnight on Saturday 18 October" for a reopening that ends then."""
    if not until or _now() >= until:
        return ""
    last_day = until.astimezone(LONDON_TZ) - dt.timedelta(days=1)
    return f"midnight on {last_day.strftime('%A')} {last_day.day} {last_day.strftime('%B')}"


def _new_applications_open(until: Optional[dt.datetime] = None) -> bool:
    return _now() < NEW_APPLICATIONS_CLOSE or bool(until and _now() < until)


def _started_applications_open(application: Optional[dict] = None, until: Optional[dt.datetime] = None) -> bool:
    if until and _now() < until:
        return True
    # An admin's reset after the close lets that one person sit it again.
    redone = _as_utc((application or {}).get("redone_at"))
    if redone and redone >= STARTED_APPLICATIONS_CLOSE:
        return True
    return _now() < STARTED_APPLICATIONS_CLOSE


async def _require_started_open(application: dict) -> None:
    until = await _extension_until(application.get("email"), application.get("oxford_email"))
    if not _started_applications_open(application, until):
        raise HTTPException(400, "Applications closed at midnight on Thursday 15 October, so this "
                                 "application can no longer be completed.")


# Closing out: once applications have closed, every one still not submitted is
# rejected and told why. Run once by Cloud Scheduler just after the deadline
# (it's idempotent, so a second run catches anyone who was mid-assessment at
# midnight). Submitted applications are never touched.
CLOSE_JOB_TOKEN = os.getenv("CLOSE_JOB_TOKEN", "")
_CLOSED_UNSUBMITTED = {
    "subject": "Alpha Fund: your application",
    "title": "Applications have closed",
    "body": ("<p>Applications for <strong>{programme}</strong> closed at midnight on Thursday 15 October. As your "
             "application wasn't submitted by then, we're unable to consider it this round.</p>"
             "<p>Thank you for your interest in Alpha Fund, and we'd encourage you to apply again in a future round.</p>"),
}


class StartApplication(BaseModel):
    programme: str
    # Only required when the account's own email isn't already an Oxford
    # address; see is_oxford_email() and the /apply/start handler.
    oxford_email: Optional[str] = None
    # Only required for a General public applicant — see the eligibility
    # check in the /apply/start handler.
    confirms_oxford_student: bool = False
    # Everyone starting a new application confirms they're applying to one
    # track (Quant or Fundamental), not both.
    confirms_one_track: bool = False


class EmailCode(BaseModel):
    code: str


class EventTicketChoice(BaseModel):
    ticket: str   # "none" | "general" | "fast_track"


class OfferResponse(BaseModel):
    response: str   # "accept" | "decline"


class ConfirmCv(BaseModel):
    # Both required (checked in confirm_cv): the account's own full_name is
    # optional and often blank or just a username, and reviewers need a real
    # name to put to the CV and to address emails to.
    first_name: str = ""
    last_name: str = ""
    college: str
    degree: str
    year_of_study: str
    linkedin: Optional[str] = None


class ReviewScore(BaseModel):
    """One reviewer's scores for one applicant, saved as they go.

    Only the fields actually sent are changed (the scoring view autosaves
    each edit on its own), and sending null clears that field. The CV is
    scored criterion by criterion ({criterion key: points}); the CV score is
    their total once every criterion is scored, and the interview the same
    way (interview_rubric). A bare cv_score or interview_score is refused.
    The written answers are scored inside the CV rubric (its two response
    criteria), so there's no separate written score. ``note`` is the
    reviewer's general comments on the applicant, shared by every section."""
    cv_rubric: Optional[Dict[str, Optional[int]]] = None
    cv_score: Optional[int] = None
    interview_rubric: Optional[Dict[str, Optional[int]]] = None
    interview_score: Optional[int] = None
    note: Optional[str] = None


class RemindRequest(BaseModel):
    note: Optional[str] = None


class BulkEmail(BaseModel):
    user_ids: List[Annotated[str, StringConstraints(pattern=r"^[^/]{1,128}$")]]   # document ids, never paths
    subject: str
    message: str
    button: bool = True


class WrittenSubmit(BaseModel):
    text: str = ""
    final: bool = False
    # Which question the text belongs to ("motivation" / "estimation"), as
    # drawn on the candidate's screen. Optional so an old client still works,
    # but without it a submit that races the server clock across the
    # motivation -> estimation boundary lands in the wrong box — see
    # submit_written.
    section: Optional[str] = None


# What the assessment page records as it happens. Each is a count, shown to
# reviewers as a signal, never an automatic penalty.
FLAG_KINDS = ("paste", "left_page", "copy", "not_fullscreen", "screenshot")


def _empty_flags() -> Dict[str, int]:
    return {k: 0 for k in FLAG_KINDS}


class FlagEvent(BaseModel):
    kind: str          # one of FLAG_KINDS


class Decision(BaseModel):
    decision: str      # "shortlist" | "auto_shortlist" | "accept" | "reject"
    note: Optional[str] = None     # auto_shortlist only: the details that back up the criterion
    reason: Optional[str] = None   # auto_shortlist only: a key of AUTO_SHORTLIST_REASONS
    message: Optional[str] = None  # a personal note from the reviewer, added to the decision email


class ApplicantMessage(BaseModel):
    message: str
    subject: Optional[str] = None


PERSONAL_NOTE_MAX = 2000
APPLICANT_MESSAGE_MAX = 5000
MESSAGE_SUBJECT_DEFAULT = "Alpha Fund: a message about your application"
MESSAGES_KEPT = 30


def _paragraphs_html(text: str) -> str:
    """Plain text from a reviewer as email HTML: escaped, a paragraph per
    blank-line-separated block, line breaks kept."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", html.escape(text.strip())) if b.strip()]
    return "".join(f"<p>{b.replace(chr(10), '<br>')}</p>" for b in blocks)


async def _reviewer_name(reviewer: User) -> str:
    by_id, by_username, _ = await _people()
    return by_id.get(str(reviewer.id)) or by_username.get(reviewer.username) or reviewer.username


class ScheduleInterview(BaseModel):
    interviewer_id: str
    when: dt.datetime          # candidate-facing slot, any ISO 8601 the browser sends
    message: Optional[str] = None


class AvailabilitySubmit(BaseModel):
    slots: List[str] = []


# ── Time helpers ──────────────────────────────────────────────────────────────

def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _as_utc(value: Any) -> Optional[dt.datetime]:
    """Coerce whatever Firestore hands back into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = dt.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, dt.datetime):
        return None
    return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value


def _left(since: Any, limit_s: float) -> float:
    """Seconds remaining on a clock that started at `since` and runs `limit_s`."""
    started = _as_utc(since)
    if started is None:
        return 0.0
    return max(0.0, limit_s - (_now() - started).total_seconds())


def _overdue(since: Any, limit_s: float) -> float:
    started = _as_utc(since)
    if started is None:
        return 0.0
    return max(0.0, (_now() - started).total_seconds() - limit_s)


def _availability_window() -> Tuple[dt.date, dt.date]:
    """
    Today's London date through AVAILABILITY_WINDOW_END, floored at
    AVAILABILITY_WINDOW_START — never offer a slot in the past, and never
    before the window officially opens. Computed fresh from the real
    calendar date rather than stored per-application, so the candidate's
    grid and every analyst's grid always agree: the only thing that can
    move this window is the date itself, which advances the same way for
    everyone looking at it.
    """
    today = _now().astimezone(LONDON_TZ).date()
    start = max(today, AVAILABILITY_WINDOW_START)
    return start, AVAILABILITY_WINDOW_END


def _parse_slot(value: str) -> Optional[dt.datetime]:
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return _as_utc(parsed)


def _valid_availability_slots(raw: List[str]) -> List[str]:
    """
    Keep only half-hour slots (on :00 or :30) that land on 7am-7pm London
    time inside the fixed availability window, deduplicated and sorted. Silently drops
    anything malformed or out-of-window rather than rejecting the whole
    submission — the grid on the frontend only ever generates well-formed
    slots, so this is a backstop against a stale or tampered client, not the
    primary validation.
    """
    start, end = _availability_window()
    seen = set()
    out: List[str] = []
    for value in raw:
        slot = _parse_slot(value)
        if slot is None:
            continue
        london = slot.astimezone(LONDON_TZ)
        if london.minute % AVAILABILITY_SLOT_MINUTES or london.second or london.microsecond:
            continue
        if not (AVAILABILITY_START_HOUR <= london.hour <= AVAILABILITY_END_HOUR):
            continue
        if not (start <= london.date() <= end):
            continue
        key = slot.astimezone(dt.timezone.utc).isoformat()
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
        if len(out) >= AVAILABILITY_MAX_SLOTS:
            break
    out.sort()
    return out


def _availability_of(application: Dict[str, Any]) -> List[str]:
    """The candidate's free slots as half-hour slot starts.

    Availability saved before the grid moved to half-hour slots was one
    entry per whole hour; each of those meant "free for the whole hour", so
    it reads back as both of that hour's half-hour slots. New saves are
    stamped ``availability_slot_minutes`` and read back as they are."""
    slots = list(application.get("availability") or [])
    if application.get("availability_slot_minutes") == AVAILABILITY_SLOT_MINUTES:
        return slots
    out: List[str] = []
    for value in slots:
        start = _parse_slot(value)
        if start is None:
            continue
        out.append(start.isoformat())
        out.append((start + dt.timedelta(minutes=30)).isoformat())
    return sorted(set(out))


def _fmt_slot(value: Any) -> str:
    slot = _as_utc(value)
    if slot is None:
        return str(value)
    london = slot.astimezone(LONDON_TZ)
    end = london + dt.timedelta(minutes=AVAILABILITY_SLOT_MINUTES)
    return f"{london.strftime('%a %d %b %Y, %H:%M')}–{end.strftime('%H:%M')} London"


# ── Storage ───────────────────────────────────────────────────────────────────

async def _load(user_id: str) -> Optional[dict]:
    doc = await db_module.db.collection(COLLECTION).document(user_id).get()
    return doc.to_dict() if doc.exists else None


async def _save(user_id: str, application: dict) -> None:
    await db_module.db.collection(COLLECTION).document(user_id).set(application)
    forget_fast_track_count()     # a ticket may have changed hands


async def _save_review(user_id: str, reviewer_id: str, entry: dict) -> None:
    """Write one reviewer's entry and nothing else. Scores autosave on every
    click, often with several reviewers on the same applicant at once;
    writing the whole application back (as _save does) would let one
    reviewer's save wipe out another's that landed a moment earlier."""
    await db_module.db.collection(COLLECTION).document(user_id).update({f"reviews.{reviewer_id}": entry})


async def _user_data(user_id: str) -> Dict[str, Any]:
    doc = await db_module.db.collection("users").document(user_id).get()
    return (doc.to_dict() or {}) if doc.exists else {}


_fast_track_seen: Optional[Tuple[float, int]] = None   # (when, count); None = not counted yet
FAST_TRACK_COUNT_SECONDS = 60.0


def forget_fast_track_count() -> None:
    """Drop the cached count: called whenever an application or an event
    sign-up is written, so a place taken or freed shows straight away."""
    global _fast_track_seen
    _fast_track_seen = None


async def _fast_track_count() -> int:
    """How many places are held — by an outreach sign-up or an application
    (see outreach.fast_track_holders). A soft ~50-place cap: counted by scan
    at claim time, not meant to defend against a burst of simultaneous
    submissions down to the person. This figure is only shown on the apply
    page (polled every few seconds), so it's kept a minute rather than
    rescanning every application and sign-up on each poll."""
    global _fast_track_seen
    if _fast_track_seen and time.monotonic() - _fast_track_seen[0] < FAST_TRACK_COUNT_SECONDS:
        return _fast_track_seen[1]
    count = len(await outreach.fast_track_holders())
    _fast_track_seen = (time.monotonic(), count)
    return count


# ── The assessment state machine ─────────────────────────────────────────────

def _close_section(oa: dict, key: str, started: Any, limit_s: float) -> None:
    """Bank whatever is in a written box — used for both questions."""
    section = oa.setdefault(key, {})
    section.setdefault("text", "")
    section["submitted_at"] = _now()
    section["seconds_used"] = round(min(limit_s - _left(started, limit_s), limit_s), 1)
    section["word_count"] = len(section["text"].split())


def _close_motivation(oa: dict, expired: bool = False) -> None:
    """Bank the motivation answer and open the estimation question.

    Submitted early, the estimation clock starts now. Run out, it starts at
    the motivation deadline itself, not whenever the server next happens to
    look: the clock runs whether the tab is open or not, so someone who
    closes the tab mid-question and comes back later finds part two has been
    running since part one ended, exactly as if they'd stayed."""
    _close_section(oa, "motivation", oa.get("started_at"), MOTIVATION_SECONDS)
    oa["section"] = "estimation"
    started = _as_utc(oa.get("started_at"))
    if expired and started is not None:
        oa["estimation_started_at"] = started + dt.timedelta(seconds=MOTIVATION_SECONDS)
    else:
        oa["estimation_started_at"] = _now()


def _close_estimation(oa: dict) -> None:
    _close_section(oa, "estimation", oa.get("estimation_started_at"), ESTIMATION_SECONDS)


def _finish(application: dict, reason: str) -> None:
    """Close the assessment out, banking whichever question was still open."""
    oa = application["oa"]
    if oa.get("section") == "motivation":
        _close_motivation(oa)
    if oa.get("section") == "estimation":
        _close_estimation(oa)
    oa["section"] = "done"
    oa["finished_at"] = _now()
    oa["finish_reason"] = reason
    application["status"] = S_SUBMITTED
    application["submitted_at"] = _now()


def resolve(application: dict) -> bool:
    """
    Bring a stored application up to date with the wall clock.

    Called on every read. Each question has its own timer and nothing else:
    an expired motivation question closes into the estimation one (whose
    clock started at the motivation deadline, see _close_motivation), and an
    expired estimation question finishes the sitting. Both can happen in one
    call, so a candidate who closes the tab at the start still gets an
    honest, finished result the next time anything reads it, and one who
    leaves it open all afternoon does not get an afternoon's thinking time.

    Returns True if anything changed and the document needs writing back.
    """
    if application.get("status") != S_OA_ACTIVE:
        return False
    oa = application.get("oa") or {}
    changed = False

    if oa.get("section") == "motivation":
        if _left(oa.get("started_at"), MOTIVATION_SECONDS) > 0:
            return False
        _close_motivation(oa, expired=True)
        changed = True

    if oa.get("section") == "estimation":
        # Estimation is the last question, so running out on it finishes the
        # sitting as a whole.
        if _left(oa.get("estimation_started_at"), ESTIMATION_SECONDS) <= 0:
            _finish(application, "completed")
            return True

    return changed


def _all_applicant_addresses(application: dict) -> List[str]:
    """Every address on file for an applicant: the Oxford email on the
    application and the account's sign-in email, each once (Oxford first).
    One address when they signed up with their Oxford email."""
    out: List[str] = []
    # An Oxford email that was never confirmed may not be theirs: nothing
    # (above all, no sign-in link) goes to it.
    oxford = None if application.get("oxford_email_verified") is False else application.get("oxford_email")
    for addr in (oxford, application.get("email")):
        addr = (addr or "").strip()
        if addr and addr.lower() not in (a.lower() for a in out):
            out.append(addr)
    return out


async def _applicant_addresses(application: dict) -> List[str]:
    """Where an applicant hears from us: every address on file, less any
    they've unticked under Email preferences on their profile."""
    addresses = _all_applicant_addresses(application)
    uid = application.get("user_id")
    if not uid or len(addresses) < 2:
        return addresses
    return mailer.apply_preferences(addresses, (await _user_data(uid)).get("email_opt_out"))


async def _applicant_to(application: dict) -> str:
    """The applicant's addresses as one To line ("" when there are none)."""
    return ", ".join(await _applicant_addresses(application))


async def _apply_button_url(uid: Optional[str], application: dict) -> str:
    """Where an email's "go to your application" button points: a link that
    signs straight into the account this application is on (from either the
    Oxford or the personal inbox, whatever the browser was signed into) and
    opens the application page. Falls back to the plain page when that
    account can't take one."""
    uid = uid or application.get("user_id")
    if uid:
        to = (await _applicant_addresses(application) or [""])[0]
        link = await account_link(uid, to, "/apply")
        if link:
            return link
    return f"{BASE_URL}/apply"


async def _send_submission_confirmation(application: dict) -> None:
    """The one email every candidate gets: proof their assessment went in."""
    to = await _applicant_to(application)
    if not to:
        return
    name = html.escape(application.get("full_name") or application.get("username") or "there")
    programme = html.escape(application.get("programme", "the programme"))
    await mailer.send_email(
        to=to,
        subject=f"Alpha Fund: your {programme} application is in",
        title="Application received",
        body_html=(
            f"<p>Hi {name},</p>"
            f"<p>This confirms your CV and assessment for <strong>{programme}</strong> "
            f"have both been submitted. The committee will review your application and "
            f"get back to you soon.</p>"
        ),
    )


async def _send_fast_track_confirmation(application: dict) -> None:
    """The Fast-Track counterpart to _send_submission_confirmation: no
    online written questions, since their CV round happens in person."""
    to = await _applicant_to(application)
    if not to:
        return
    name = html.escape(application.get("full_name") or application.get("username") or "there")
    programme = html.escape(application.get("programme", "the programme"))
    await mailer.send_email(
        to=to,
        subject=f"Alpha Fund: your {programme} application is in",
        title="Application received",
        body_html=(
            f"<p>Hi {name},</p>"
            f"<p>This confirms your CV for <strong>{programme}</strong> has been submitted. "
            f"As a Fast-Track applicant, your CV round happens in person at the CV clinic at "
            f"Quant Outreach, in place of the online written questions. We'll be in touch "
            f"after that.</p>"
        ),
    )


async def _resolve_and_notify(uid: str, application: dict) -> bool:
    """
    ``resolve()``, plus the one-time email that fires the moment a sitting
    actually closes out.

    Centralised here rather than in ``resolve()`` itself so the state machine
    stays a pure function over a dict; every candidate-facing endpoint that
    can cause a submission to complete calls this instead of calling
    ``resolve()`` and ``_save()`` separately. The ``confirmation_sent_at``
    flag makes it idempotent — ``/apply/state`` is polled once a second while
    the OA is live, so this runs far more often than the submission itself
    changes state.
    """
    changed = resolve(application)
    if changed and application["status"] == S_SUBMITTED and not application.get("confirmation_sent_at"):
        await _send_submission_confirmation(application)
        application["confirmation_sent_at"] = _now()
    if changed:
        await _save(uid, application)
    return changed


async def _finish_and_persist(uid: str, application: dict, reason: str) -> None:
    """The direct-completion counterpart to ``_resolve_and_notify``: used where
    the last numerical answer finishes the sitting on the spot, rather than
    the clock catching up to it on a later read."""
    _finish(application, reason)
    if not application.get("confirmation_sent_at"):
        await _send_submission_confirmation(application)
        application["confirmation_sent_at"] = _now()
    await _save(uid, application)


def _oa_view(application: dict) -> Dict[str, Any]:
    oa = application["oa"]
    out: Dict[str, Any] = {
        "section": oa["section"],
    }
    if oa["section"] == "motivation":
        out["motivation"] = {
            "prompt": MOTIVATION_PROMPT,
            "text": (oa.get("motivation") or {}).get("text", ""),
            "seconds_left": round(_left(oa.get("started_at"), MOTIVATION_SECONDS), 1),
            "seconds_total": MOTIVATION_SECONDS,
        }
    elif oa["section"] == "estimation":
        out["estimation"] = {
            "prompt": ESTIMATION_PROMPT,
            "text": (oa.get("estimation") or {}).get("text", ""),
            "seconds_left": round(_left(oa.get("estimation_started_at"), ESTIMATION_SECONDS), 1),
            "seconds_total": ESTIMATION_SECONDS,
        }
    return out


# ── Pages ─────────────────────────────────────────────────────────────────────

@router.get("", include_in_schema=False)
async def apply_page(request: Request):
    return templates.TemplateResponse("apply.html", {
        "request": request,
        "app_name": "AlphaBook",
        "motivation_minutes": MOTIVATION_SECONDS // 60,
        "estimation_minutes": ESTIMATION_SECONDS // 60,
        "session_minutes": SESSION_SECONDS // 60,
        "new_applications_open": _new_applications_open(),
        "new_close_label": NEW_CLOSE_LABEL,
    })


# ── Candidate API ─────────────────────────────────────────────────────────────

@router.get("/state")
async def state(user: User = Depends(current_user_for_polling)):
    """Everything the apply page needs: eligibility, CV, and the live clocks."""
    uid = str(user.id)
    data = await _user_data(uid)
    membership = mb.membership_of(data)
    is_reviewer = bool(user.is_admin) or membership in mb.ANALYST_MEMBERSHIPS

    account_email = data.get("email") or ""
    reopened_until = await _extension_until(account_email)
    out: Dict[str, Any] = {
        # Closing dates, for the notices on the apply page.
        "new_applications_open": _new_applications_open(reopened_until),
        "new_close_label": NEW_CLOSE_LABEL,
        "started_close_label": STARTED_CLOSE_LABEL,
        "reopened_until_label": _until_label(reopened_until),
        "eligible": mb.can_apply({**data, "is_admin": user.is_admin}),
        "membership": membership,
        "programmes": mb.apply_programmes_for(membership),
        # Shown on the choose-programme step as "not available right now —
        # will become available next term" rather than removed outright.
        "disabled_programmes": sorted(mb.DISABLED_PROGRAMMES),
        "cv_uploaded": bool(data.get("cv_blob_path")),
        "full_name": data.get("full_name") or "",
        "graduation_year": data.get("graduation_year"),
        "motivation_prompt": MOTIVATION_PROMPT,
        "estimation_prompt": ESTIMATION_PROMPT,
        "year_of_study_options": YEAR_OF_STUDY_OPTIONS,
        "account_email": account_email,
        # Whether the choose-programme step needs to ask for an Oxford email:
        # false when the account itself signed up with one.
        "needs_oxford_email": not is_oxford_email(account_email),
        # Analyst (either track) is the ceiling — someone already there has
        # nothing left to apply for, so the page points them at reviewing.
        "is_reviewer": is_reviewer,
        # Lets the "nothing to apply for" screen say "You're an admin"
        # rather than assuming every reviewer is a Quant Analyst.
        "is_admin": bool(user.is_admin),
        "rules": {
            "session_seconds": SESSION_SECONDS,
            "motivation_seconds": MOTIVATION_SECONDS,
            "estimation_seconds": ESTIMATION_SECONDS,
        },
    }

    if membership in mb.ANALYST_MEMBERSHIPS:
        # Nothing below matters once someone has reached the ceiling — not
        # even an old application record, which the review-page link
        # replaces entirely rather than showing a stale "accepted" screen.
        out["status"] = "analyst"
        return out

    application = await _load(uid)
    if application is None:
        out["status"] = "none"
        # A Fast-Track place held from the events page: the programme step
        # says so, since after it they only need their CV and details.
        try:
            out["event_signup"] = await outreach.ticket_of(uid)
        except Exception:
            out["event_signup"] = None
        return out

    await _resolve_and_notify(uid, application)
    if await _adopt_event_signup(uid, application):
        await _save(uid, application)

    out["status"] = application["status"]
    reopened_until = await _extension_until(account_email, application.get("oxford_email")) or reopened_until
    out["started_applications_open"] = _started_applications_open(application, reopened_until)
    out["new_applications_open"] = _new_applications_open(reopened_until)
    out["reopened_until_label"] = _until_label(reopened_until)
    out["programme"] = application.get("programme")
    out["oxford_email"] = application.get("oxford_email") or ""
    out["needs_email_code"] = _needs_email_code(application)
    # Seconds until "Send a new code" may be pressed (a code was just sent).
    code_sent = _as_utc((application.get("oxford_email_check") or {}).get("sent_at"))
    out["email_code_resend_in"] = (max(0, int((EMAIL_CODE_RESEND_GAP - (_now() - code_sent)).total_seconds()) + 1)
                                   if code_sent and _now() - code_sent < EMAIL_CODE_RESEND_GAP else 0)
    out["applied_at"] = application.get("created_at")
    # Carried at every status, not just "cv" — the submitted/shortlisted/
    # decided screens all need to know whether this was a Fast-Track
    # application to explain why there's no written assessment to show.
    out["event_ticket"] = application.get("event_ticket")
    out["is_fast_tracked"] = application.get("event_ticket") == EVENT_TICKET_FAST_TRACK
    if application["status"] == S_CV:
        remaining = max(0, FAST_TRACK_CAPACITY - await _fast_track_count())
        out["fast_track_remaining"] = remaining
        out["fast_track_full"] = remaining <= 0
        out["fast_track_capacity"] = FAST_TRACK_CAPACITY
        # Whatever they've already signed up for on the events page, so the
        # choice step can show it and let them simply continue.
        out["event_signup"] = await outreach.ticket_of(uid)
        out["event"] = await outreach.event_summary()
        out["fast_track_used"] = _fast_track_used(application)
        profile_first, _, profile_last = (data.get("full_name") or "").strip().partition(" ")
        out["first_name"] = application.get("first_name") or profile_first
        out["last_name"] = application.get("last_name") or profile_last.strip()
        out["college"] = application.get("college") or ""
        out["degree"] = application.get("degree") or ""
        out["year_of_study"] = application.get("year_of_study") or ""
        out["linkedin"] = application.get("linkedin") or ""
    if application["status"] == S_OA_ACTIVE:
        out["oa"] = _oa_view(application)
    elif application["status"] in (S_SUBMITTED, S_SHORTLISTED, *DECIDED):
        out["submitted_at"] = application.get("submitted_at")
        out["decision"] = application["status"] if application["status"] in DECIDED else None
        # Lets the pipeline view show whether a decided application passed
        # through the interview stage or was decided straight from submitted.
        out["was_shortlisted"] = bool(application.get("shortlisted_at"))
        interview = application.get("interview")
        if interview:
            out["interview"] = _interview_view(interview)
        if application["status"] == S_SHORTLISTED:
            out["availability"] = _availability_of(application)
            out["availability_locked"] = _availability_locked(application)
        if application["status"] in DECIDED:
            # A decided application doesn't disappear — the candidate keeps
            # seeing the outcome — but if they're still eligible (accepted
            # into Bootcamp, or rejected and free to try again), the page
            # offers a button to start a fresh one rather than that ever
            # happening silently.
            out["can_apply_again"] = out["eligible"]
        if application["status"] == S_ACCEPTED:
            out["offer_response"] = (application.get("offer_response") or {}).get("response")
            if not out["offer_response"]:
                out["can_apply_again"] = False      # the offer comes first
            if out["offer_response"] == "accepted" and application.get("programme") in mb.BOOTCAMP_MEMBERSHIPS:
                out["bootcamp_schedule"] = bootcamp_schedule()
    return out


# The Quant Bootcamp's Sunday sessions, shown to everyone who has accepted a
# place. The first starts earlier (a game before the lecture).
BOOTCAMP_VENUE = "Gillis Lecture Theatre, Balliol College"
BOOTCAMP_SCHEDULE: List[Dict[str, Any]] = [
    {"date": dt.date(2026, 10, 25), "start": "13:15", "end": "16:00", "title": "Game + Introduction to Machine Learning"},
    {"date": dt.date(2026, 11, 1), "start": "13:15", "end": "16:00", "title": ""},
    {"date": dt.date(2026, 11, 8), "start": "14:00", "end": "16:00", "title": ""},
    {"date": dt.date(2026, 11, 15), "start": "14:00", "end": "16:00", "title": ""},
    {"date": dt.date(2026, 11, 22), "start": "14:00", "end": "16:00", "title": ""},
    {"date": dt.date(2026, 11, 29), "start": "14:00", "end": "16:00", "title": ""},
]


def _clock_12h(hhmm: str) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    return f"{h % 12 or 12}{':%02d' % m if m else ''}"


def bootcamp_schedule() -> List[Dict[str, Any]]:
    """The sessions as the page shows them: each marked done, next or
    upcoming by London time (a session is done once it has ended)."""
    now = _now().astimezone(LONDON_TZ)
    out, next_marked = [], False
    for i, sess in enumerate(BOOTCAMP_SCHEDULE, start=1):
        h, m = (int(x) for x in sess["end"].split(":"))
        ended = now >= dt.datetime.combine(sess["date"], dt.time(h, m), tzinfo=LONDON_TZ)
        status = "done" if ended else ("upcoming" if next_marked else "next")
        next_marked = next_marked or not ended
        d = sess["date"]
        pm = "pm" if int(sess["end"][:2]) >= 12 else "am"
        out.append({"number": i, "date": d.isoformat(), "date_label": f"{d.strftime('%A')} {d.day} {d.strftime('%B')}",
                    "time_label": f"{_clock_12h(sess['start'])}–{_clock_12h(sess['end'])} {pm}",
                    "title": sess["title"], "venue": BOOTCAMP_VENUE, "status": status})
    return out


def _availability_locked(application: Dict[str, Any]) -> bool:
    """Availability is fixed once an interview is booked, unless a reviewer
    has since asked for new availability (a no-show, a clash): that reopens
    the grid until the next booking."""
    interview = application.get("interview") or {}
    return interview.get("status") == INTERVIEW_CONFIRMED and not application.get("availability_reopened")


def _interview_view(interview: Dict[str, Any]) -> Dict[str, Any]:
    """The candidate-facing slice of an interview record — everything here is
    already meant for them, since it's their own application."""
    return {
        "status": interview.get("status"),
        "when": interview.get("when"),
        "interviewer_name": interview.get("interviewer_name"),
        "interviewer_email": interview.get("interviewer_email"),
        "message": interview.get("message") or "",
        "meet_link": interview.get("meet_link") or "",
    }


def _resolve_oxford_email(account_email: str, provided: Optional[str]) -> str:
    """
    The Oxford address to send this candidate's updates to.

    An account that already signed up with an Oxford address uses that one,
    with nothing to type. Everyone else — a personal Gmail, most sign-ups
    before the college terms start — has to name one explicitly, because
    that's the only address the committee is willing to send decisions to.
    """
    if is_oxford_email(account_email):
        return account_email.strip().lower()
    candidate = (provided or "").strip().lower()
    if not _valid_oxford_email(candidate):
        raise HTTPException(
            400,
            "Enter the Oxford email address (ending in ox.ac.uk) we should use "
            "for updates about your application.",
        )
    return candidate


# A typed address whose domain can't take mail (pemb.ox.ac.uk for Pembroke's
# pmb.ox.ac.uk, catz for stcatz) used to get a code that bounced straight
# back to us, and the person sat waiting for it. Every real Oxford mail
# domain has an MX record and a typo has none, so the address is refused on
# the spot instead. Our own lookup failing (timeout, no resolver) isn't held
# against them.
_OXFORD_DOMAIN_TYPOS = {
    "pemb": "pmb", "pembroke": "pmb", "catz": "stcatz", "stcatherines": "stcatz", "linc": "lincoln",
    "hildas": "st-hildas", "sthildas": "st-hildas", "hughs": "st-hughs", "sthughs": "st-hughs",
    "annes": "st-annes", "stannes": "st-annes", "johns": "sjc", "stjohns": "sjc", "magdalen": "magd",
    "worcester": "worc", "univ": "univ", "lmh": "lmh", "teddy": "seh", "sehall": "seh", "wadham": "wadham",
    "hertford": "hertford", "somerville": "some", "trinity": "trinity", "oriel": "oriel", "queens": "queens",
    "christchurch": "chch", "exeter": "exeter", "new": "new", "merton": "merton", "balliol": "balliol",
}
_mail_domain_cache: Dict[str, bool] = {}


async def _domain_takes_mail(domain: str) -> bool:
    if domain in _mail_domain_cache:
        return _mail_domain_cache[domain]
    try:
        import dns.asyncresolver
        import dns.resolver
        resolver = dns.asyncresolver.Resolver()
        resolver.lifetime = 3
        try:
            await resolver.resolve(domain, "MX")
            ok = True
        except dns.resolver.NXDOMAIN:
            ok = False
        except dns.resolver.NoAnswer:
            # No MX, but a domain with an address record still takes mail.
            try:
                await resolver.resolve(domain, "A")
                ok = True
            except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
                ok = False
    except Exception:
        return True
    _mail_domain_cache[domain] = ok
    return ok


async def _require_mail_domain(address: str) -> None:
    domain = address.rsplit("@", 1)[-1]
    if await _domain_takes_mail(domain):
        return
    local = address.split("@", 1)[0]
    sub = domain[: -len("." + _OXFORD_SUFFIX)] if domain.endswith("." + _OXFORD_SUFFIX) else ""
    fix = _OXFORD_DOMAIN_TYPOS.get(sub)
    hint = (f" Did you mean {local}@{fix}.{_OXFORD_SUFFIX}?" if fix and fix != sub
            else " Check it for typos (your college's address is on your university email).")
    raise HTTPException(400, f"{address} can't receive email: there's no such domain as {domain}.{hint}")


@router.post("/start")
async def start_application(req: StartApplication, user: User = Depends(current_user)):
    """Open an application (one request at a time per person: see _code_lock)."""
    async with _code_lock(str(user.id)):
        return await _start_application(req, user)


async def _start_application(req: StartApplication, user: User):
    """
    Open an application to a Bootcamp or Analyst programme.

    Also how a Bootcamp member applies on to Analyst, and how anyone whose
    last application was decided (accepted into Bootcamp, or rejected) opens
    a fresh one — see the DECIDED branch below.
    """
    uid = str(user.id)
    data = await _user_data(uid)
    if not mb.can_apply({**data, "is_admin": user.is_admin}):
        raise HTTPException(
            403,
            "Applications are open to general accounts below Analyst. "
            "You are already at the top of the programme, or hold a recruiter "
            "or host role.",
        )
    membership = mb.membership_of(data)
    allowed_programmes = mb.apply_programmes_for(membership)
    if req.programme not in allowed_programmes:
        raise HTTPException(400, f"Choose one of: {', '.join(allowed_programmes)}")
    if not mb.is_programme_open(req.programme):
        raise HTTPException(
            400,
            f"{req.programme} applications use a separate form, which isn't currently "
            "open on this platform.",
        )

    # General public applicants aren't Alpha Fund members yet, so nothing else
    # on the account vouches for them being current Oxford students — ask
    # directly. Anyone already a member (general, or progressing from
    # Bootcamp) has already cleared that bar, so there's nothing to re-confirm.
    if membership == mb.M_PUBLIC and not req.confirms_oxford_student:
        raise HTTPException(
            400,
            "Confirm you are currently studying at the University of Oxford to continue.",
        )

    oxford_email = _resolve_oxford_email(data.get("email") or "", req.oxford_email)
    if oxford_email != (data.get("email") or "").strip().lower():
        await _require_mail_domain(oxford_email)   # typed, not the account's own verified address
    # One application per Oxford email: someone who already applied from
    # another account is sent back to it, not given a second application.
    other = await application_using_email(oxford_email, exclude_uid=uid)
    if other:
        raise HTTPException(409, already_linked_message(await account_hint(other)))

    existing = await _load(uid)
    if existing is None or existing["status"] in DECIDED:
        if not _new_applications_open(await _extension_until(data.get("email"), oxford_email)):
            raise HTTPException(400, "Applications are now closed. New applications closed at midnight "
                                     "on Wednesday 14 October.")
    else:
        await _require_started_open(existing)
    if existing is not None and existing.get("status") == S_ACCEPTED and not existing.get("offer_response"):
        raise HTTPException(400, "You have an offer waiting: accept or decline it first.")
    # Applicants can apply to Quant or Fundamental, not both: asked of every
    # new application (switching programme or fixing the Oxford email on one
    # that's already under way doesn't ask again).
    if (existing is None or existing["status"] in DECIDED) and not req.confirms_one_track:
        raise HTTPException(
            400,
            "Confirm you're applying to either Quant or Fundamental, not both, to continue.",
        )
    if existing is not None and existing["status"] not in DECIDED:
        # Switching programme (or fixing the Oxford address) before the
        # assessment starts is free; afterwards the paper has already been
        # sat and both are fixed.
        if existing["status"] not in (S_CV, S_OA_READY):
            raise HTTPException(400, "Your application is already under way")
        existing["programme"] = req.programme
        changed_email = existing.get("oxford_email") != oxford_email
        existing["oxford_email"] = oxford_email
        if membership == mb.M_PUBLIC:
            existing["confirmed_oxford_student"] = True
        if changed_email:
            await _require_oxford_email_proof(existing, data)
        await _save(uid, existing)
        return {"ok": True, "status": existing["status"], "programme": req.programme,
                "needs_email_code": _needs_email_code(existing)}

    application = {
        "user_id": uid,
        "username": user.username,
        "full_name": data.get("full_name") or "",
        "email": data.get("email") or "",
        "oxford_email": oxford_email,
        "applicant_category": membership,
        "confirmed_oxford_student": membership == mb.M_PUBLIC,
        "confirmed_one_track_at": _now(),
        "programme": req.programme,
        # Always start at the CV step, even for someone whose profile already
        # has one on file — jumping straight to oa_ready here used to skip
        # the explicit "is this still up to date?" question entirely, and
        # skip stamping this application's own CV snapshot along with it
        # (cv-confirm is the only place that happens).
        "status": S_CV,
        "created_at": _now(),
        "flags": _empty_flags(),
    }
    if existing is not None and existing["status"] in DECIDED:
        # A fresh application over a decided one — keep a breadcrumb of the
        # prior outcome for the admin rather than silently discarding it.
        application["previous_application"] = {
            "programme": existing.get("programme"),
            "status": existing["status"],
            "decided_at": existing.get("decided_at"),
            # Remembered so Fast-Track can't be used a second time: the
            # outreach sign-up outlives the decision, and would otherwise
            # carry straight into this fresh application (see
            # _fast_track_used).
            "event_ticket": existing.get("event_ticket"),
        }
    await _adopt_event_signup(uid, application)
    await _require_oxford_email_proof(application, data)
    await _save(uid, application)
    return {"ok": True, "status": application["status"], "programme": req.programme,
            "needs_email_code": _needs_email_code(application)}


# ── Proving the Oxford email ───────────────────────────────────────────────
# The account's own email is verified at sign-up, but the Oxford address
# typed on the application (when the account uses another one) used to be
# taken on trust, so a made-up ox.ac.uk address could stand in for a real
# student. Now a 6-digit code goes to that address and the application can't
# go any further until it comes back. Applications from before this have no
# ``oxford_email_verified`` field and are left as they were.
EMAIL_CODE_TTL = dt.timedelta(minutes=30)
EMAIL_CODE_MAX_TRIES = 5
EMAIL_CODE_RESEND_GAP = dt.timedelta(seconds=60)
# Oxford's mail filter can hold our emails for minutes, so by the time the
# first code lands the person has often asked for another. Every code sent
# in the last 30 minutes stays valid, not just the latest.
EMAIL_CODE_KEEP = 5
# Across every address and resend, per application per day: a 6-digit code
# can't be ground down by asking for new ones (or switching addresses) and
# guessing again.
EMAIL_CODE_SENDS_PER_DAY = 10
EMAIL_CODE_WRONG_PER_DAY = 20
_DAY = dt.timedelta(days=1)

# One application's code is checked, sent or changed one request at a time:
# otherwise a burst of parallel guesses all read "0 tries" before any of
# them is counted. One process serves the site (Cloud Run max-instances 1),
# so a lock in memory is enough.
_code_locks: Dict[str, asyncio.Lock] = {}


def _code_lock(uid: str) -> asyncio.Lock:
    if len(_code_locks) > 5000:
        for k in [k for k, lock in _code_locks.items() if not lock.locked()]:
            del _code_locks[k]
    return _code_locks.setdefault(uid, asyncio.Lock())


def _recent(times: Any) -> List[dt.datetime]:
    return [t for t in (times or []) if _as_utc(t) and _now() - _as_utc(t) < _DAY]


def _code_hash(uid: str, code: str) -> str:
    return hashlib.sha256(f"{uid}:{code}".encode()).hexdigest()


def _needs_email_code(application: dict) -> bool:
    return application.get("oxford_email_verified") is False


def _live_code_hashes(check: dict) -> List[str]:
    """The hashes of every code still within its 30 minutes. Older records
    hold a single ``hash``/``expires_at``; newer ones a ``codes`` list."""
    now = _now()
    codes = check.get("codes")
    if codes is None:
        codes = [{"hash": check.get("hash", ""), "expires_at": check.get("expires_at")}]
    return [c["hash"] for c in codes if (_as_utc(c.get("expires_at")) or now) > now]


async def _require_oxford_email_proof(application: dict, account: Dict[str, Any]) -> None:
    """Mark the application's Oxford email as proven, or send it a code.

    Proven straight away when it's the account's own email: that address was
    verified when the account was made (no session is issued until it is)."""
    oxford = (application.get("oxford_email") or "").lower()
    if oxford and oxford == (account.get("email") or "").strip().lower():
        application["oxford_email_verified"] = True
        application.pop("oxford_email_check", None)
        return
    application["oxford_email_verified"] = False
    await _send_email_code(application)


async def _send_email_code(application: dict) -> None:
    log_ = application.get("email_code_log") or {}
    sends = _recent(log_.get("sends"))
    if len(sends) >= EMAIL_CODE_SENDS_PER_DAY:
        raise HTTPException(429, "That's a lot of codes today. Use one you've already been sent, "
                                 "or try again tomorrow.")
    application["email_code_log"] = {**log_, "sends": sends + [_now()]}
    code = f"{secrets.randbelow(10 ** 6):06d}"
    previous = application.get("oxford_email_check") or {}
    # Codes for a different address die with it; same address, they live on.
    same_address = previous.get("to") == application["oxford_email"]
    live = [c for c in (previous.get("codes") or []) if same_address][-(EMAIL_CODE_KEEP - 1):]
    if same_address and "hash" in previous and not previous.get("codes"):
        live = [{"hash": previous["hash"], "expires_at": previous.get("expires_at")}]
    application["oxford_email_check"] = {
        "to": application["oxford_email"],
        "codes": live + [{"hash": _code_hash(application["user_id"], code), "expires_at": _now() + EMAIL_CODE_TTL}],
        "sent_at": _now(), "expires_at": _now() + EMAIL_CODE_TTL, "tries": 0,
        "sends": int(previous.get("sends") or 0) + 1 if same_address else 1,
    }
    await mailer.send_email(
        to=application["oxford_email"],
        subject="Alpha Fund: confirm your Oxford email",   # the code stays out of subjects and logs
        title="Confirm your Oxford email",
        body_html=(f"<p>Your code to confirm this email for your Alpha Fund application is:</p>"
                   f"<p style=\"font-size:28px;font-weight:700;letter-spacing:4px;\">{code}</p>"
                   f"<p>Enter it on the application page. It expires in "
                   f"{int(EMAIL_CODE_TTL.total_seconds() // 60)} minutes. If you didn't ask for this, "
                   f"you can ignore this email.</p>"),
    )


def _require_proven_email(application: dict) -> None:
    if _needs_email_code(application):
        raise HTTPException(400, "Confirm your Oxford email first: enter the code we sent to it")


@router.post("/verify-email")
async def verify_email(req: EmailCode, user: User = Depends(current_user)):
    """Check the code sent to the application's Oxford email."""
    async with _code_lock(str(user.id)):
        return await _verify_email(req, user)


async def _verify_email(req: EmailCode, user: User) -> Dict[str, Any]:
    uid = str(user.id)
    application = await _load(uid)
    if application is None:
        raise HTTPException(400, "Start an application first")
    await _require_started_open(application)
    if not _needs_email_code(application):
        return {"ok": True, "verified": True}
    check = application.get("oxford_email_check") or {}
    live = _live_code_hashes(check) if check else []
    if not live:
        raise HTTPException(400, "That code has expired. Send a new one.")
    if int(check.get("tries") or 0) >= EMAIL_CODE_MAX_TRIES:
        raise HTTPException(400, "Too many wrong codes. Send a new one.")
    log_ = application.get("email_code_log") or {}
    wrong = _recent(log_.get("wrong"))
    if len(wrong) >= EMAIL_CODE_WRONG_PER_DAY:
        raise HTTPException(429, "Too many wrong codes today. Try again tomorrow, or ask us to confirm it.")
    code = re.sub(r"\D", "", req.code or "")
    given = _code_hash(uid, code)
    if not any(hmac.compare_digest(given, h) for h in live):
        check["tries"] = int(check.get("tries") or 0) + 1
        application["oxford_email_check"] = check
        application["email_code_log"] = {**log_, "wrong": wrong + [_now()]}
        await _save(uid, application)
        raise HTTPException(400, "That code isn't right. Check the email and try again.")
    # Proven now; but if someone else proved this address first, it's theirs.
    other = await application_using_email(application.get("oxford_email") or "", exclude_uid=uid)
    if other:
        raise HTTPException(409, already_linked_message(await account_hint(other)))
    application["oxford_email_verified"] = True
    application["oxford_email_verified_at"] = _now()
    application.pop("oxford_email_check", None)
    await _save(uid, application)
    return {"ok": True, "verified": True}


@router.post("/resend-email-code")
async def resend_email_code(user: User = Depends(current_user)):
    """Send a fresh code (at most one a minute)."""
    async with _code_lock(str(user.id)):
        return await _resend_email_code(user)


async def _resend_email_code(user: User) -> Dict[str, Any]:
    uid = str(user.id)
    application = await _load(uid)
    if application is None or not _needs_email_code(application):
        raise HTTPException(400, "There's no email waiting to be confirmed")
    sent = _as_utc((application.get("oxford_email_check") or {}).get("sent_at"))
    if sent and _now() - sent < EMAIL_CODE_RESEND_GAP:
        left = int((EMAIL_CODE_RESEND_GAP - (_now() - sent)).total_seconds()) + 1
        raise HTTPException(400, f"Wait {left}s before asking for another code. Every code we've sent "
                                 f"in the last {int(EMAIL_CODE_TTL.total_seconds() // 60)} minutes still works.")
    await _send_email_code(application)
    await _save(uid, application)
    return {"ok": True}


def _fast_track_used(application: dict) -> bool:
    """True when this person's previous (decided) application already went
    through Fast-Track. It's a one-off route past the written assessment, not
    a standing pass — someone who used it and was turned down sits the
    assessment like everyone else next time. The same goes for an application
    an admin sent back through a redo (see redo_application): it has been
    moved onto the written route and mustn't be able to pick Fast-Track again
    from the CV step."""
    previous = application.get("previous_application") or {}
    return (previous.get("event_ticket") == EVENT_TICKET_FAST_TRACK
            or application.get("redo_previous_ticket") == EVENT_TICKET_FAST_TRACK)


async def _adopt_event_signup(uid: str, application: dict) -> bool:
    """Someone who signed up for the CV clinic + Fast-Track on the events
    page before applying shouldn't be asked to pick a ticket again: their
    place becomes the application's ticket, and they go straight on to the
    CV and details, which is all a Fast-Track application needs. Fast-Track
    only: a general-attendance sign-up still sees the choice step (with it
    pre-selected), since that route goes on to the online assessment. Not
    when Fast-Track has already been used, or once the event is over.
    Returns whether the application took the ticket from the sign-up."""
    if application.get("status") != S_CV or application.get("event_ticket"):
        return False
    try:
        signup = await outreach.ticket_of(uid)
    except Exception:
        # A convenience, never a blocker: if the sign-up can't be read, they
        # simply see the ticket choice as before.
        log.warning("applications: couldn't read %s's event sign-up", uid)
        return False
    if signup != EVENT_TICKET_FAST_TRACK or _fast_track_used(application):
        return False
    if await outreach.event_has_ended():
        return False
    application["event_ticket"] = signup
    application["event_registered_at"] = _now()
    application["event_ticket_from_signup"] = True
    return True


async def fast_track_refusal(uid: str) -> Optional[str]:
    """Why the events page must not hand this person a Fast-Track place, or
    None if it may. Two cases, both about an application still in flight:

    * It has already chosen its ticket and moved past the CV step on the
      ordinary route. Taking a place then would count against the 50 and put
      them on the Fast-Track roster while their application still requires
      the assessment.
    * It's a reapplication after one that already used Fast-Track — the same
      once-only rule choose_event_ticket enforces, which the events page
      would otherwise get around (a sign-up made here carries into the
      application's choice screen).

    Moving between General and not attending stays allowed — neither changes
    the route. Kept here, next to event_ticket_locked, so events.py doesn't
    need to know the statuses."""
    application = await _load(uid)
    if not application or application.get("status") in DECIDED:
        return None
    if application.get("event_ticket") == EVENT_TICKET_FAST_TRACK:
        return None
    if application.get("status") != S_CV:
        return "You've already chosen your ticket in your application."
    if _fast_track_used(application):
        return "Fast-Track can only be used once — choose General attendance or Not attending."
    return None


async def event_ticket_locked(uid: str) -> bool:
    """True once an application has been fast-tracked past the CV step: the
    ticket is fixed then (it's what skipped the written assessment), so the
    events page mustn't be able to change it underneath the application."""
    application = await _load(uid)
    return bool(application
                and application.get("status") != S_CV
                and application.get("event_ticket") == EVENT_TICKET_FAST_TRACK)


async def sync_event_ticket(uid: str, ticket: str) -> None:
    """Carry a change made on the events page into an application that has
    already been through the choice step. One that hasn't is left alone, so
    it still shows the choice screen with the sign-up pre-selected."""
    application = await _load(uid)
    if application and application.get("status") == S_CV and application.get("event_ticket"):
        application["event_ticket"] = ticket
        application["event_registered_at"] = _now()
        await _save(uid, application)


@router.post("/event-ticket")
async def choose_event_ticket(req: EventTicketChoice, user: User = Depends(current_user)):
    """
    Register for the outreach event — General Attendance, Fast-Track CV
    Clinic, or not attending — as the first step of the application, before
    the CV step. Only available before a CV has been confirmed: once the
    application has moved on, the ticket (and what it unlocks) is fixed.
    """
    uid = str(user.id)
    application = await _load(uid)
    if application is None:
        raise HTTPException(400, "Start an application first")
    if application["status"] != S_CV:
        raise HTTPException(400, "Event registration is only available before you confirm your CV")
    await _require_started_open(application)
    _require_proven_email(application)
    if req.ticket not in EVENT_TICKETS:
        raise HTTPException(400, "Unknown ticket type")
    if req.ticket != EVENT_TICKET_NONE and await outreach.event_has_ended():
        # Same rule as the events page: once the event is over there's no
        # ticket left to take — and Fast-Track in particular must not become
        # a way past the written assessment after the CV clinic has happened.
        raise HTTPException(400, "The Quant Outreach event has already taken place")
    if req.ticket == EVENT_TICKET_FAST_TRACK and _fast_track_used(application):
        raise HTTPException(400, "Fast-Track can only be used once — choose General attendance "
                                 "or Not attending.")

    # The choice *is* the event sign-up (shared with the events page), so it
    # lands there too. Capacity is checked inside — only for claiming a new
    # Fast-Track place, never for keeping or leaving one.
    await outreach.set_ticket(uid, user.username, req.ticket)

    application["event_ticket"] = req.ticket
    application["event_registered_at"] = _now()
    await _save(uid, application)
    return {"ok": True, "event_ticket": req.ticket}


@router.post("/cv-confirm")
async def confirm_cv(payload: ConfirmCv, user: User = Depends(current_user)):
    """
    Confirm the CV now on the profile is the one to review, along with the
    college/degree/year/LinkedIn every applicant gives regardless of event
    ticket. A Fast-Track applicant skips straight to submitted from here —
    no written assessment — everyone else moves on to it as usual.
    """
    uid = str(user.id)
    application = await _load(uid)
    if application is None:
        raise HTTPException(400, "Start an application first")
    if application["status"] not in (S_CV, S_OA_READY):
        return {"ok": True, "status": application["status"]}
    await _require_started_open(application)
    _require_proven_email(application)

    data = await _user_data(uid)
    if not data.get("cv_blob_path"):
        raise HTTPException(400, "Upload your CV before continuing")

    first_name = " ".join((payload.first_name or "").split())[:100]
    last_name = " ".join((payload.last_name or "").split())[:100]
    if not first_name or not last_name:
        raise HTTPException(400, "Enter your first and last name to continue")
    college = (payload.college or "").strip()[:200]
    degree = (payload.degree or "").strip()[:200]
    year_of_study = (payload.year_of_study or "").strip()[:50]
    if not college or not degree or not year_of_study:
        raise HTTPException(400, "Fill in your college, degree and year of study to continue")

    application["cv_blob_path"] = data["cv_blob_path"]
    application["cv_confirmed_at"] = _now()
    # The name typed here is the one reviewers see and emails use, and it's
    # saved to the profile too, so the whole site shows the same name for
    # them (the profile's name is also what the CV book prints).
    application["first_name"] = first_name
    application["last_name"] = last_name
    application["full_name"] = f"{first_name} {last_name}"
    if (data.get("full_name") or "").strip() != application["full_name"]:
        await db_module.db.collection("users").document(uid).update({"full_name": application["full_name"]})
    application["email"] = data.get("email") or application.get("email", "")
    application["college"] = college
    application["degree"] = degree
    application["year_of_study"] = year_of_study
    application["linkedin"] = (payload.linkedin or "").strip()[:300] or None

    if application.get("event_ticket") == EVENT_TICKET_FAST_TRACK:
        # Fast-Track replaces the online written questions with a CV round
        # in person at the CV clinic, so there's nothing more to sit online:
        # the application is submitted now, and scored on the onsite rubric.
        application["status"] = S_SUBMITTED
        application["submitted_at"] = _now()
        await _save(uid, application)
        if not application.get("confirmation_sent_at"):
            await _send_fast_track_confirmation(application)
            application["confirmation_sent_at"] = _now()
            await _save(uid, application)
        return {"ok": True, "status": S_SUBMITTED}

    application["status"] = S_OA_READY
    await _save(uid, application)
    return {"ok": True, "status": S_OA_READY}


@router.post("/oa/start")
async def start_oa(user: User = Depends(current_user)):
    """
    Start the clock. One attempt, and it does not stop for anything.
    """
    uid = str(user.id)
    application = await _load(uid)
    if application is None:
        raise HTTPException(400, "Start an application first")
    if application["status"] == S_CV:
        raise HTTPException(400, "Upload your CV before starting the assessment")
    if application["status"] != S_OA_READY:
        raise HTTPException(400, "You have already sat the assessment")
    await _require_started_open(application)
    _require_proven_email(application)

    # Re-check the CV at the last moment: it can be deleted between confirming
    # and starting, and an application without one is not reviewable.
    data = await _user_data(uid)
    if not data.get("cv_blob_path"):
        application["status"] = S_CV
        await _save(uid, application)
        raise HTTPException(400, "Your CV is no longer on file — upload it again")

    now = _now()
    application["status"] = S_OA_ACTIVE
    application["oa"] = {
        "started_at": now,
        "section": "motivation",
        "motivation": {"prompt": MOTIVATION_PROMPT, "text": ""},
        "estimation": {"prompt": ESTIMATION_PROMPT, "text": ""},
    }
    await _save(uid, application)
    return {"ok": True, "status": S_OA_ACTIVE}


@router.get("/oa/state")
async def oa_state(user: User = Depends(current_user_for_polling)):
    """The live assessment, resolved against the server clock on every read."""
    uid = str(user.id)
    application = await _load(uid)
    if application is None:
        return {"status": "none"}
    await _resolve_and_notify(uid, application)
    if application["status"] != S_OA_ACTIVE:
        return {"status": application["status"]}
    return {"status": S_OA_ACTIVE, "oa": _oa_view(application)}


@router.post("/oa/written")
async def submit_written(req: WrittenSubmit, user: User = Depends(current_user)):
    """
    Save whichever question is currently open — as a draft while they type,
    or as final. Submitting the motivation question early moves straight on
    to the estimation one; submitting the estimation question finishes the
    sitting.

    Drafts matter: the clock runs whether the tab is open or not, so a
    crash mid-answer should not cost the whole thing.
    """
    uid = str(user.id)
    application = await _load(uid)
    if application is None or application.get("status") != S_OA_ACTIVE:
        raise HTTPException(400, "No assessment in progress")

    changed = await _resolve_and_notify(uid, application)
    oa = application.get("oa") or {}
    section = oa.get("section")

    if req.section and req.section != section:
        # Written for a question the server has already closed — typically
        # the browser's zero-second auto-submit of part one landing just after
        # a poll moved the sitting on to part two. Never let it fill in (let
        # alone finish) the question that's open now; at most it tops up the
        # part-one answer it was actually written for.
        await _bank_late_motivation(uid, application, req)
        return {"ok": True, "status": application["status"], "section": section, "stale": True}

    if changed:
        # The clock beat this submission; whatever was last autosaved stands.
        return {"ok": True, "status": application["status"], "section": section}

    if section not in ("motivation", "estimation"):
        return {"ok": True, "status": application["status"], "section": section}

    part = oa.setdefault(section, {})
    part["prompt"] = MOTIVATION_PROMPT if section == "motivation" else ESTIMATION_PROMPT
    part["text"] = (req.text or "")[:20000]

    if req.final:
        if section == "motivation":
            _close_motivation(oa)
            await _save(uid, application)
        else:
            await _finish_and_persist(uid, application, "completed")
        return {"ok": True, "status": application["status"], "section": oa["section"]}

    await _save(uid, application)
    return {"ok": True, "status": application["status"], "section": oa["section"]}


async def _bank_late_motivation(uid: str, application: dict, req: WrittenSubmit) -> None:
    """
    Keep a part-one answer that arrived a moment after its own deadline.

    Only when the question was closed *by the clock* (it used its full
    allotment — a candidate who submitted early has already said that was
    their answer, and a stale draft mustn't overwrite it) and only within
    LATE_SUBMIT_GRACE_SECONDS of that deadline. The text is replaced and its
    word count recomputed; ``seconds_used`` and every clock stay exactly as
    they were, so this never buys extra time on either question.
    """
    if req.section != "motivation":
        return
    oa = application.get("oa") or {}
    motivation = oa.get("motivation") or {}
    if "submitted_at" not in motivation:
        return
    if (motivation.get("seconds_used") or 0) < MOTIVATION_SECONDS:
        return
    if _overdue(oa.get("started_at"), MOTIVATION_SECONDS) > LATE_SUBMIT_GRACE_SECONDS:
        return
    motivation["text"] = (req.text or "")[:20000]
    motivation["word_count"] = len(motivation["text"].split())
    await _save(uid, application)


@router.post("/oa/flag")
async def flag(req: FlagEvent, user: User = Depends(current_user)):
    """
    Count a paste attempt, a tab-away, copying the question, leaving full
    screen, or a screenshot key during the assessment.

    Recorded as a signal for the reviewer, never as an automatic penalty — a
    dropped connection and a second monitor look identical from here.
    """
    if req.kind not in FLAG_KINDS:
        raise HTTPException(400, "Unknown event")
    uid = str(user.id)
    application = await _load(uid)
    if application is None or application.get("status") != S_OA_ACTIVE:
        return {"ok": True}
    flags = application.setdefault("flags", _empty_flags())
    flags[req.kind] = int(flags.get(req.kind, 0)) + 1
    await _save(uid, application)
    return {"ok": True}


@router.post("/offer")
async def respond_to_offer(req: OfferResponse, user: User = Depends(current_user)):
    """Accept or decline the place offered, Bootcamp or Analyst alike. Once,
    from the platform; after that a change goes through the committee.
    Accepting is what lets them in: it grants the programme's membership.
    Declining leaves their membership as it was."""
    if req.response not in ("accept", "decline"):
        raise HTTPException(400, "Respond with accept or decline")
    uid = str(user.id)
    application = await _load(uid)
    if application is None or application.get("status") != S_ACCEPTED:
        raise HTTPException(400, "There's no offer to respond to")
    if application.get("offer_response"):
        raise HTTPException(400, "You've already responded to this offer. To change it, please contact us.")
    response = "accepted" if req.response == "accept" else "declined"
    application["offer_response"] = {"response": response, "at": _now()}
    await _save(uid, application)
    if response == "accepted":
        await _grant_membership(uid, application.get("programme"))
    return {"ok": True, "offer_response": response}


@router.post("/availability")
async def submit_availability(req: AvailabilitySubmit, user: User = Depends(current_user)):
    """
    Save which hours a shortlisted candidate is free for an interview.

    Whole-hour clicks on a two-week grid, not free text — an analyst picks
    one of these slots to actually schedule the interview, so the shape has
    to match exactly what the admin page renders. Locked once the interview
    itself is confirmed, since changing availability after a time is fixed
    has nothing left to do.
    """
    uid = str(user.id)
    application = await _load(uid)
    if application is None:
        raise HTTPException(404, "No application on file")
    if application.get("status") != S_SHORTLISTED:
        raise HTTPException(400, "Availability can only be set once you've been shortlisted for interview")
    if _availability_locked(application):
        raise HTTPException(400, "Your interview is already scheduled, so there's nothing left to set")

    application["availability"] = _valid_availability_slots(req.slots)
    application["availability_slot_minutes"] = AVAILABILITY_SLOT_MINUTES
    application["availability_updated_at"] = _now()
    await _save(uid, application)
    return {"ok": True, "availability": application["availability"]}


# ── Admin / reviewer ─────────────────────────────────────────────────────────

def _review_summary(application: Dict[str, Any], viewer_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Every reviewer's CV/written/interview scores, and the averages across them.

    Several Quant Analyst members can score the same applicant independently;
    nothing here picks a single reviewer's word over another's, which is the
    whole point of averaging instead of just taking the latest score entered.
    Interview scores apply to everyone alike, fast-tracked or not — unlike
    the written score, there's no route through the pipeline that skips the
    interview itself.
    """
    reviews = application.get("reviews") or {}
    # A CV score only counts once that reviewer has scored every criterion
    # of the rubric this applicant is scored on, and it's always the total
    # of those criteria, so a rubric change can't leave a stale total behind.
    fast_tracked = application.get("event_ticket") == EVENT_TICKET_FAST_TRACK
    cv_keys = [c["key"] for c in _cv_rubric_for(fast_tracked)]
    cv_scores = [sum(r["cv_rubric"][k] for k in cv_keys) for r in reviews.values()
                 if isinstance(r.get("cv_rubric"), dict) and all(k in r["cv_rubric"] for k in cv_keys)]

    def _given(key: str) -> List[int]:
        return [r[key] for r in reviews.values() if r.get(key) is not None]

    def _avg(scores: List[int]) -> Optional[float]:
        return round(sum(scores) / len(scores), 1) if scores else None

    interview_scores = [r["interview_score"] for r in reviews.values()
                        if r.get("interview_rubric") and r.get("interview_score") is not None]
    return {
        "count": len(reviews),
        "cv_avg": _avg(cv_scores),
        "cv_max": _cv_max(fast_tracked),
        "interview_avg": _avg(interview_scores),
        "interview_max": INTERVIEW_MAX,
        # How many reviewers each average is over — each section is scored
        # by whoever chose to score it, not necessarily everyone.
        "cv_n": len(cv_scores), "interview_n": len(interview_scores),
        "entries": sorted(
            [{"reviewer_id": rid, **r} for rid, r in reviews.items()],
            key=lambda r: r.get("updated_at") or _now(),
        ),
        "mine": reviews.get(viewer_id) if viewer_id else None,
    }


def _admin_interview_view(interview: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """The interview record with its datetimes normalised to plain aware
    UTC — Firestore can hand back a provider-specific datetime subclass, and
    the admin template calls .strftime() on `when` directly. `when_london` is
    the same instant converted for display, since the template shows it in
    London time to match the availability grid."""
    if not interview:
        return None
    when = _as_utc(interview.get("when"))
    return {
        **interview,
        "when": when,
        "when_london": when.astimezone(LONDON_TZ) if when else None,
        "scheduled_at": _as_utc(interview.get("scheduled_at")),
    }


def _review_row(uid: str, application: Dict[str, Any], viewer_id: Optional[str] = None) -> Dict[str, Any]:
    oa = application.get("oa") or {}
    motivation = oa.get("motivation") or {}
    estimation = oa.get("estimation") or {}
    interview_view = _admin_interview_view(application.get("interview"))
    review_summary = _review_summary(application, viewer_id)
    # Surfaced as its own tab on the admin page: an interview assigned to me
    # that I haven't yet logged a score for. Drops off once I score it, once
    # it's declined (nothing to do here until it's rescheduled), or once
    # someone else is proposed instead.
    is_my_pending_interview = bool(
        interview_view and viewer_id
        and interview_view.get("interviewer_id") == viewer_id
        and interview_view.get("status") != INTERVIEW_DECLINED
        and (review_summary.get("mine") or {}).get("interview_score") is None
    )
    return {
        "user_id": uid,
        "username": application.get("username", "?"),
        "full_name": application.get("full_name") or "",
        "email": application.get("email") or "",
        "oxford_email": application.get("oxford_email") or "",
        # Stuck at the code step: how many codes went out, and when the last did.
        "needs_email_code": _needs_email_code(application),
        "email_code_sends": int((application.get("oxford_email_check") or {}).get("sends") or 0),
        "email_code_sent_at": _as_utc((application.get("oxford_email_check") or {}).get("sent_at")),
        "oxford_email_verified_by": application.get("oxford_email_verified_by") or "",
        "applicant_category": application.get("applicant_category") or "",
        "confirmed_oxford_student": bool(application.get("confirmed_oxford_student")),
        "programme": application.get("programme", ""),
        "status": application.get("status", S_CV),
        "event_ticket": application.get("event_ticket") or EVENT_TICKET_NONE,
        "is_fast_tracked": application.get("event_ticket") == EVENT_TICKET_FAST_TRACK,
        "college": application.get("college") or "",
        "degree": application.get("degree") or "",
        "year_of_study": application.get("year_of_study") or "",
        "linkedin": application.get("linkedin") or "",
        "created_at": _as_utc(application.get("created_at")),
        "submitted_at": _as_utc(application.get("submitted_at")),
        "last_reminded_at": _as_utc(application.get("last_reminded_at")),
        "decided_at": _as_utc(application.get("decided_at")),
        "decided_by": application.get("decided_by") or "",
        "cv_uploaded": bool(application.get("cv_blob_path")),
        "motivation_text": motivation.get("text", ""),
        "motivation_words": motivation.get("word_count") or len((motivation.get("text") or "").split()),
        "motivation_seconds": motivation.get("seconds_used"),
        "estimation_text": estimation.get("text", ""),
        "estimation_words": estimation.get("word_count") or len((estimation.get("text") or "").split()),
        "estimation_seconds": estimation.get("seconds_used"),
        "flags": application.get("flags") or {},
        "finish_reason": oa.get("finish_reason"),
        "decision_note": application.get("decision_note") or "",
        "review": review_summary,
        "interview": interview_view,
        "is_my_pending_interview": is_my_pending_interview,
        "shortlisted_at": _as_utc(application.get("shortlisted_at")),
        "shortlisted_by": application.get("shortlisted_by") or "",
        "auto_shortlist": application.get("auto_shortlist"),
        "moved_to_bootcamp": application.get("moved_to_bootcamp"),
        # The latest programme move either way, for the card's tag and Comments.
        "programme_move": max((m for m in (application.get("moved_to_bootcamp"), application.get("moved_to_analyst")) if m),
                              key=lambda m: _as_utc(m.get("at")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
                              default=None),
        "can_move_to_analyst": (application.get("programme") in ANALYST_FOR_BOOTCAMP
                                and application.get("status") in (S_SUBMITTED, S_SHORTLISTED)),
        "last_availability_request": (application.get("availability_requests") or [None])[-1],
        "waitlist": application.get("waitlist") if application.get("status") == S_SHORTLISTED else None,
        "messages": [{**m, "at": _as_utc(m.get("at"))} for m in (application.get("messages") or [])][::-1],
        "decision_message": ({**application["decision_message"], "at": _as_utc(application["decision_message"].get("at"))}
                             if application.get("decision_message") else None),
        "reject_later": (application.get("reject_later")
                         if application.get("status") in (S_SUBMITTED, S_SHORTLISTED) else None),
        "offer_response": (application.get("offer_response") or {}).get("response"),
        "can_move_to_bootcamp": (application.get("programme") in BOOTCAMP_FOR_ANALYST
                                 and application.get("status") in (S_SUBMITTED, S_SHORTLISTED)),
        "availability": _availability_of(application),
        "availability_updated_at": _as_utc(application.get("availability_updated_at")),
        # A shortlisted candidate with an interview booked has moved on to the
        # Interview tab of the review page; one who has sent availability but
        # isn't booked yet is listed first under Shortlisted.
        "has_availability": bool(application.get("availability")),
        "interview_booked": bool(interview_view and interview_view.get("status") != INTERVIEW_DECLINED),
        "previous_application": (
            {**application["previous_application"],
             "decided_at": _as_utc(application["previous_application"].get("decided_at"))}
            if application.get("previous_application") else None
        ),
    }


# ── Read-mostly collections, cached briefly ──────────────────────────────────
# The review page needs every user's name (three times over: the cards, the
# outreach roster and the interviewer list) and every event sign-up, on every
# load and after every action. Read in full each time, that was ~1,300 of the
# ~1,700 document reads a page load cost, and the bulk of the Firestore bill.
# Names, roles and sign-ups change rarely, so one read a minute is plenty.
# Keyed by the database object too, so a different database (a test's fake
# one) never sees another's cached copy. One instance only (max-instances 1),
# so the cache is never split across servers.
_CACHE_SECONDS = 60.0
_collection_cache: Dict[Tuple[int, str], Tuple[float, List[Tuple[str, dict]]]] = {}


async def _cached_collection(name: str) -> List[Tuple[str, dict]]:
    """Every document in ``name`` as (id, data), at most a minute old."""
    key = (id(db_module.db), name)
    hit = _collection_cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _CACHE_SECONDS:
        return hit[1]
    query = db_module.db.collection(name)
    if name in _CACHED_FIELDS:
        query = query.select(_CACHED_FIELDS[name])     # only what the review page reads
    docs = [(d.id, d.to_dict() or {}) for d in await query.get()]
    _collection_cache[key] = (now, docs)
    return docs


# Whole user documents are big and there are hundreds: the review page only
# needs these fields from each.
_CACHED_FIELDS = {"users": ["full_name", "username", "email", "membership", "track", "is_admin", "cv_blob_path"]}


async def live_applications() -> List[Tuple[str, Dict[str, Any]]]:
    """Every application of the current cycle as (user id, application).

    Past cycles' applications stay in the collection, marked archived, so
    their owners can still see their outcome. Reading them all in full just
    to skip them would get slower every year: first one small projected
    query says which are live, then only those are fetched."""
    coll = db_module.db.collection(COLLECTION)
    flags = await coll.select([ARCHIVED]).get()
    live_ids = [d.id for d in flags if not (d.to_dict() or {}).get(ARCHIVED)]
    if not live_ids:
        return []
    out: List[Tuple[str, Dict[str, Any]]] = []
    async for snap in db_module.db.get_all([coll.document(i) for i in live_ids]):
        if snap.exists and not is_archived(data := snap.to_dict() or {}):
            out.append((snap.id, data))
    order = {uid: i for i, uid in enumerate(live_ids)}
    out.sort(key=lambda pair: order.get(pair[0], 0))
    return out


class _CachedDoc:
    """Just enough of a Firestore snapshot for the loops below."""
    def __init__(self, doc_id: str, data: dict):
        self.id, self._data = doc_id, data

    def to_dict(self) -> dict:
        return self._data


async def _list_reviewers() -> List[Dict[str, str]]:
    """Everyone who could plausibly be assigned to interview a candidate:
    admins and Analyst members (Fundamental or Quant), provided they have an
    email on file — without one there's nothing to put in the invite."""
    docs = [_CachedDoc(i, d) for i, d in await _cached_collection("users")]
    out: List[Dict[str, str]] = []
    for d in docs:
        data = d.to_dict() or {}
        email = data.get("email") or ""
        if not email:
            continue
        if data.get("is_admin") or mb.membership_of(data) in mb.ANALYST_MEMBERSHIPS:
            out.append({
                "id": d.id,
                "name": data.get("full_name") or data.get("username") or d.id,
                "email": email,
            })
    out.sort(key=lambda r: r["name"].lower())
    return out


async def _ranked_rows(viewer_id: str, only: Optional[List[str]] = None,
                       archived: Optional[List[Tuple[str, Dict[str, Any]]]] = None) -> List[Dict[str, Any]]:
    """Every applicant, ranked by CV round score (the CV screen's ranking) —
    shared by the admin page and the Excel export so the two never disagree.

    Two scores per row, both on a 10-point scale so the CV round (out of 18)
    and the interview (out of 15) can be averaged:

    * ``cv_rank_score``: the CV round alone. What ``rank`` is by.
    * ``combined_score``: the average of the CV round and the interview
      round, which the page ranks the shortlist by. With no interview
      scored yet it's just the CV round.

    Someone nobody has finished scoring sorts to the bottom rather than
    reading as a zero, since they haven't had their turn.
    """
    if archived is not None:
        # A past cycle's frozen copy (the archive page): as it was, nothing resolved.
        applications = list(archived)
    elif only is not None:
        # Just these applicants (the page refreshing the cards it acted on):
        # a read each, rather than every application.
        applications = [(uid, a) for uid in only if (a := await _load(uid)) is not None and not is_archived(a)]
    else:
        applications = await live_applications()
    # An assessment only closes itself when the candidate's own page checks
    # in after the clock runs out, so someone who walked away mid-sitting
    # would read "sitting now" here forever. Close those out on the way past
    # (submitting whatever was saved, and sending the usual confirmation).
    for uid, application in applications:
        if archived is None and application.get("status") == S_OA_ACTIVE:
            await _resolve_and_notify(uid, application)
    rows = [_review_row(uid, application, viewer_id=viewer_id) for uid, application in applications]
    await _use_real_names(rows)

    def _on_ten(avg: Optional[float], out_of: int) -> Optional[float]:
        return round(avg * SCORE_MAX / out_of, 2) if avg is not None else None

    for r in rows:
        review = r["review"]
        cv = _on_ten(review["cv_avg"], review["cv_max"])
        interview = _on_ten(review["interview_avg"], review["interview_max"])
        parts = [v for v in (cv, interview) if v is not None]
        r["cv_rank_score"] = cv
        r["combined_score"] = round(sum(parts) / len(parts), 2) if parts else None
    # Highest CV score first; level scores (and everyone unscored) in the
    # order they submitted, earliest first; never-submitted last.
    far_future = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    rows.sort(key=lambda r: (
        r["cv_rank_score"] is None,
        -(r["cv_rank_score"] or 0),
        r["submitted_at"] or far_future,
        (r["username"] or "").lower(),
    ))
    for i, r in enumerate(rows, start=1):
        r["rank"] = i if r["cv_rank_score"] is not None else None
    return rows


async def _with_name(user_id: str, application: dict) -> dict:
    """Fill in the applicant's name from their profile when the application
    has none of its own (one from before names were asked for), so emails and
    calendar invites greet them by name rather than by username. In memory
    only; whatever saves the application next keeps it."""
    if not (application.get("full_name") or "").strip():
        name = ((await _user_data(user_id)).get("full_name") or "").strip()
        if name:
            application["full_name"] = name
    return application


async def _people() -> Tuple[Dict[str, str], Dict[str, str], set]:
    """Everyone's display name, by user id and by username: their profile's
    full name, or their username if they haven't set one. Plus the ids of
    everyone with a CV on their profile."""
    by_id: Dict[str, str] = {}
    by_username: Dict[str, str] = {}
    with_cv: set = set()
    for doc_id, data in await _cached_collection("users"):
        d = _CachedDoc(doc_id, data)
        name = (data.get("full_name") or "").strip() or data.get("username") or ""
        by_id[d.id] = name
        if data.get("username"):
            by_username[data["username"]] = name
        if data.get("cv_blob_path"):
            with_cv.add(d.id)
    return by_id, by_username, with_cv


async def _use_real_names(rows: List[Dict[str, Any]]) -> None:
    """Put people's names, not their account usernames, everywhere the review
    page and export show someone: the applicant (when their application has
    no name of its own, e.g. one from before names were asked for), each
    reviewer, and whoever shortlisted, decided or auto-shortlisted.
    Reviews and decisions store the username (or id) of whoever made them,
    so a name set or changed later still shows up.

    Also marks a CV as on file when it's on the applicant's profile but the
    application hasn't picked it up yet (uploaded, but "confirm" never
    clicked): the CV link serves the profile's CV first anyway."""
    by_id, by_username, with_cv = await _people()

    def name(username: str) -> str:
        return by_username.get(username, username) if username else username

    for r in rows:
        if not r.get("full_name"):
            r["full_name"] = by_id.get(r["user_id"], "")
        r["cv_uploaded"] = r["cv_uploaded"] or r["user_id"] in with_cv
        for e in r["review"]["entries"]:
            e["reviewer_name"] = by_id.get(e.get("reviewer_id"), "") or name(e.get("reviewer_name", ""))
        r["shortlisted_by"] = name(r.get("shortlisted_by") or "")
        r["decided_by"] = name(r.get("decided_by") or "")
        if r.get("auto_shortlist"):
            r["auto_shortlist"] = {**r["auto_shortlist"], "by": name(r["auto_shortlist"].get("by") or "")}


async def _outreach_roster(rows: List[Dict[str, Any]]) -> tuple:
    """Who's coming to the outreach event, by ticket, oldest sign-up first.

    Built from the event sign-ups (so someone who registered on the events
    page but hasn't started an application is here too) plus any application
    whose ticket says so, with the application's college/degree/CV where one
    exists. Not the score ranking — a roster reads as "who signed up"."""
    by_uid = {r["user_id"]: r for r in rows}
    names, _, _ = await _people()
    entries: Dict[str, Dict[str, Any]] = {}
    # Cached like the names: this is only the page's roster. The Fast-Track
    # capacity check reads the sign-ups fresh (outreach.confirmed_signups).
    confirmed = [s for _, s in await _cached_collection(outreach.SIGNUPS)
                 if s.get("event_id") == outreach.OUTREACH_EVENT_ID and s.get("status") == "confirmed"]
    for s in confirmed:
        uid = s.get("user_id")
        entries[uid] = {"ticket": s.get("ticket"), "at": s.get("created_at"), "signup": s}
    for r in rows:
        if r["event_ticket"] in (EVENT_TICKET_FAST_TRACK, EVENT_TICKET_GENERAL) and r["user_id"] not in entries:
            entries[r["user_id"]] = {"ticket": r["event_ticket"], "at": r["created_at"], "signup": None}

    fast, general = [], []
    for uid, e in entries.items():
        app_row = by_uid.get(uid)
        if app_row is not None:
            row = {**app_row, "has_application": True}
        else:
            s = e["signup"] or {}
            row = {"user_id": uid, "has_application": False, "username": s.get("username", ""),
                   "full_name": names.get(uid) or s.get("full_name", ""), "college": "", "degree": "",
                   "year_of_study": "", "cv_uploaded": False}
        row["_at"] = _as_utc(e["at"]) or _now()
        (fast if e["ticket"] == EVENT_TICKET_FAST_TRACK else general).append(row)
    fast.sort(key=lambda r: r["_at"])
    general.sort(key=lambda r: r["_at"])
    return fast, general


def _card_version(row: Dict[str, Any]) -> str:
    """A fingerprint of everything on a card, so the page can tell which
    cards someone else has changed since it loaded and bring just those in.
    Not the rank: that moves whenever anyone else is scored, and the page
    works it out itself."""
    return hashlib.sha1(json.dumps({k: v for k, v in row.items() if k != "rank"},
                                   sort_keys=True, default=str).encode()).hexdigest()[:12]


_ONLY_MAX = 25


@router.get("/admin/versions")
async def admin_card_versions(reviewer: User = Depends(require_reviewer)):
    """Every card's fingerprint: what the page compares, when it's been left
    open a while, to fetch only the cards that changed (not the whole page)."""
    rows = await _ranked_rows(str(reviewer.id))
    return {"versions": {r["user_id"]: _card_version(r) for r in rows}}


@router.get("/admin", include_in_schema=False)
async def admin_applications(request: Request, reviewer: User = Depends(require_reviewer),
                             only: Optional[str] = None):
    """The review page. ``only=uid,uid`` renders just those applicants' cards,
    for the page to swap in after an action, instead of everything again."""
    wanted = [u for u in (only or "").split(",") if u][:_ONLY_MAX] if only is not None else None
    rows = await _ranked_rows(str(reviewer.id), only=wanted)
    for r in rows:
        r["v"] = _card_version(r)
    scored = [r for r in rows if r["review"]["count"] > 0]
    fast_track_rows, general_rows = await _outreach_roster(rows) if wanted is None else ([], [])
    # Who's been let back in after the close, by address, for the cards.
    reopened: Dict[str, Dict[str, str]] = {}
    for d in await db_module.db.collection(EXTENSIONS).get():
        label = _until_label(_as_utc((d.to_dict() or {}).get("until")))
        if label:
            reopened[d.id] = {"label": label, "by": (d.to_dict() or {}).get("by") or ""}
    context = {
        "request": request,
        "app_name": "AlphaBook",
        "rows": rows,
        "reopened": reopened,
        "total": len(rows),
        "scored": len(scored),
        "motivation_prompt": MOTIVATION_PROMPT,
        "estimation_prompt": ESTIMATION_PROMPT,
        "is_admin": reviewer.is_admin,
        "mail_sender": mailer.sender() or gcal.ACCOUNT_EMAIL,
        "score_min": SCORE_MIN,
        "score_max": SCORE_MAX,
        "online_cv_rubric": ONLINE_CV_RUBRIC,
        "onsite_cv_rubric": ONSITE_CV_RUBRIC,
        "auto_shortlist_reasons": AUTO_SHORTLIST_REASONS,
        "note_max_chars": NOTE_MAX_CHARS,
        "interview_rubric": INTERVIEW_RUBRIC,
        "interview_max": INTERVIEW_MAX,
        "interview_timers": INTERVIEW_TIMERS,
        "reviewers": await _list_reviewers(),
        "viewer_id": str(reviewer.id),
        "interview_minutes": INTERVIEW_MINUTES,
        "fast_track_rows": fast_track_rows,
        "general_rows": general_rows,
        "fast_track_capacity": FAST_TRACK_CAPACITY,
    }
    # With a full round of applicants this page is hundreds of cards: seconds
    # of template rendering. In a worker thread, so everyone else's requests
    # (live games above all) keep being answered while it's built.
    html_page = await asyncio.to_thread(templates.get_template("applications_admin.html").render, context)
    return HTMLResponse(html_page)


@router.get("/admin/interview-guide", include_in_schema=False)
async def interview_guide(request: Request, reviewer: User = Depends(require_reviewer)):
    """The scoring guide: both CV-round rubrics with the automatic shortlist
    criteria, then the interview rubric and its rules. The scoring view uses
    the same rubrics and hint schedule."""
    return templates.TemplateResponse("interview_guide.html", {
        "request": request,
        "app_name": "AlphaBook",
        "online_cv_rubric": ONLINE_CV_RUBRIC,
        "onsite_cv_rubric": ONSITE_CV_RUBRIC,
        "auto_shortlist_reasons": AUTO_SHORTLIST_REASONS,
        "cv_max": _cv_max(False),
        "interview_rubric": INTERVIEW_RUBRIC,
        "interview_max": INTERVIEW_MAX,
        "interview_timers": INTERVIEW_TIMERS,
    })


@router.get("/admin/export.xlsx", include_in_schema=False)
async def export_applications(reviewer: User = Depends(require_reviewer)):
    """
    Every applicant as one spreadsheet row: contact details, the combined
    and per-category reviewer scores, both written answers, every reviewer's
    individual note, interview status, and the availability they submitted.
    Open to the same audience as the admin page itself — anyone who can read
    this on screen can already see everything that ends up in the file.
    """
    return export_workbook(await _ranked_rows(str(reviewer.id)),
                           f"alpha_fund_applicants_{_now().strftime('%Y%m%d')}.xlsx")


def export_workbook(rows: List[Dict[str, Any]], filename: str) -> StreamingResponse:
    """The review page's spreadsheet for these rows (also the archive's)."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Applicants"
    headers = [
        "Rank", "Username", "Full name", "Email", "Oxford email", "Category",
        "Event ticket", "College", "Degree", "Year of study", "LinkedIn",
        "Programme", "Status", "Combined score (/10)", "CV avg (/18)", "Interview avg (/15)",
        "Reviewer count", "Reviewer notes", "Created at", "Submitted at",
        "Shortlisted at", "Decided at", "Decided by", "Decision note",
        "CV on file", "Motivation minutes", "Motivation text",
        "Estimation minutes", "Estimation text", "Paste flags", "Left-page flags",
        "Copy flags", "Not-full-screen flags", "Screenshot flags",
        "Interview status", "Interview when", "Interviewer", "Interview message",
        "Availability submitted",
    ]
    ws.append(headers)

    def _dt(value: Any) -> str:
        v = _as_utc(value)
        return v.strftime("%Y-%m-%d %H:%M UTC") if v else ""

    for r in rows:
        def _score(e: Dict[str, Any], key: str) -> Any:
            # A key that exists with a None value (scored CV, not yet the
            # interview) reads as a dash, not the word "None".
            return "—" if e.get(key) is None else e[key]

        def _cv(e: Dict[str, Any]) -> str:
            if e.get("cv_score") is None:
                return "—"
            return f"{e['cv_score']}/{e.get('cv_max') or r['review']['cv_max']}"

        def _interview(e: Dict[str, Any]) -> str:
            if e.get("interview_score") is None:
                return "—"
            return f"{e['interview_score']}/{INTERVIEW_MAX}"

        reviewer_notes = "; ".join(
            f"{e['reviewer_name']}: CV {_cv(e)}, interview {_interview(e)}"
            + (f' ("{e["note"]}")' if e.get("note") else "")
            for e in r["review"]["entries"]
        )
        interview = r.get("interview") or {}
        availability = "; ".join(_fmt_slot(v) for v in r.get("availability") or [])
        fast_tracked = r["is_fast_tracked"]
        ws.append([
            r["rank"] or "", r["username"], r["full_name"], r["email"], r["oxford_email"],
            r["applicant_category"],
            r["event_ticket"], r["college"], r["degree"], r["year_of_study"], r["linkedin"],
            r["programme"], r["status"],
            r["combined_score"] if r["combined_score"] is not None else "",
            r["review"]["cv_avg"] if r["review"]["cv_avg"] is not None else "",
            r["review"]["interview_avg"] if r["review"]["interview_avg"] is not None else "",
            r["review"]["count"], reviewer_notes,
            _dt(r["created_at"]), _dt(r["submitted_at"]), _dt(r["shortlisted_at"]),
            _dt(r["decided_at"]), r["decided_by"], r["decision_note"],
            "Yes" if r["cv_uploaded"] else "No",
            "Fast-tracked" if fast_tracked else (round(r["motivation_seconds"] / 60, 1) if r["motivation_seconds"] else ""),
            "Fast-Track: CV round in person, no online answers" if fast_tracked else r["motivation_text"],
            "Fast-tracked" if fast_tracked else (round(r["estimation_seconds"] / 60, 1) if r["estimation_seconds"] else ""),
            "Fast-Track: CV round in person, no online answers" if fast_tracked else r["estimation_text"],
            r["flags"].get("paste", 0), r["flags"].get("left_page", 0),
            r["flags"].get("copy", 0), r["flags"].get("not_fullscreen", 0), r["flags"].get("screenshot", 0),
            interview.get("status") or "", _dt(interview.get("when")),
            interview.get("interviewer_name") or "", interview.get("message") or "",
            availability or "None submitted",
        ])

    widths = [6, 14, 18, 24, 24, 16, 14, 20, 18, 12, 26,
              16, 12, 14, 8, 12, 14, 40, 17, 17, 17, 17, 14, 24,
              10, 12, 50, 12, 50, 10, 12, 10, 14, 12, 14, 17, 16, 30, 40]
    for i, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    # Long free text (the two written answers, reviewers' notes, the
    # interview message, availability) wraps within its column rather than
    # running on as one line, and every row reads from the top.
    wrapped = {headers.index(h) + 1 for h in (
        "Reviewer notes", "Decision note", "Motivation text", "Estimation text",
        "Interview message", "Availability submitted")}
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=cell.column in wrapped, vertical="top")
    ws.freeze_panes = "C2"   # headers and names stay put while scrolling

    text_only(wb)   # nothing typed by a user runs as a formula
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/admin/{user_id}/cv", include_in_schema=False)
async def applicant_cv(user_id: str, reviewer: User = Depends(require_live_reviewer)):
    """Stream an applicant's CV for review."""
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")

    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")

    # Prefer whatever is on the profile now — the reviewer wants the current
    # CV — and fall back to the path snapshotted when they applied.
    data = await _user_data(user_id)
    blob_name = data.get("cv_blob_path") or application.get("cv_blob_path")
    if not blob_name:
        raise HTTPException(404, "That applicant has no CV on file")

    pdf = await asyncio.to_thread(db_module.bucket.blob(blob_name).download_as_bytes)
    return StreamingResponse(
        io.BytesIO(pdf),
        media_type="application/pdf",
        # Kept by this reviewer's browser for ten minutes, so stepping back
        # and forth in the scoring view doesn't download the same CV again.
        headers={"Content-Disposition": 'inline; filename="cv.pdf"', "Cache-Control": "private, max-age=600"},
    )


def _checked_cv_rubric(raw: Dict[str, Optional[int]], fast_tracked: bool) -> Dict[str, int]:
    """The criteria scored so far, each with one of its own options' points.
    May be partial (the scoring view saves as each one is picked); a null
    value un-scores that criterion."""
    criteria = _cv_rubric_for(fast_tracked)
    allowed = {c["key"]: {o["points"] for o in c["options"]} for c in criteria}
    out: Dict[str, int] = {}
    for key, points in raw.items():
        # Not part of this applicant's rubric (e.g. left over from an older
        # version of it): dropped rather than refused, so it can't block a
        # reviewer's autosave.
        if points is None or key not in allowed:
            continue
        if points not in allowed[key]:
            raise HTTPException(400, f"That isn't one of the options for {key}")
        out[key] = int(points)
    return out


def _checked_interview_rubric(raw: Dict[str, Optional[int]]) -> Dict[str, int]:
    """Like _checked_cv_rubric: the criteria scored so far, each with one of
    its own options' points; a null value un-scores that criterion."""
    allowed = {c["key"]: {o["points"] for o in c["options"]} for c in INTERVIEW_RUBRIC}
    out: Dict[str, int] = {}
    for key, points in raw.items():
        if points is None and key in allowed:
            continue
        if key not in allowed:
            raise HTTPException(400, f"Unknown interview criterion: {key}")
        if points not in allowed[key]:
            raise HTTPException(400, f"That isn't one of the options for {key}")
        out[key] = int(points)
    return out


@router.post("/admin/{user_id}/score")
async def submit_score(user_id: str, payload: ReviewScore, reviewer: User = Depends(require_live_reviewer)):
    """
    Save this reviewer's scores and comments for one applicant.

    One entry per reviewer, keyed by their own id, so any number of
    reviewers can score the same applicant and the averages always reflect
    everyone's latest. Only the fields in the request change — the scoring
    view autosaves every click and keystroke on its own — and null clears a
    field, so everything stays editable at any time.
    """
    sent = payload.model_fields_set
    if "cv_score" in sent and payload.cv_score is not None:
        raise HTTPException(400, "Score the CV using the criteria")
    if "interview_score" in sent and payload.interview_score is not None:
        raise HTTPException(400, "Score the interview using the criteria")
    fields = sent & {"cv_rubric", "interview_rubric", "note"}
    if not fields:
        raise HTTPException(400, "Enter at least one score")

    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    if application.get("status") not in SCORABLE:
        raise HTTPException(400, "This application hasn't been submitted yet — nothing to score")

    fast_tracked = application.get("event_ticket") == EVENT_TICKET_FAST_TRACK
    reviews = application.setdefault("reviews", {})
    entry = dict(reviews.get(str(reviewer.id), {}))
    entry["reviewer_name"] = reviewer.username

    if "cv_rubric" in fields:
        cv_rubric = _checked_cv_rubric(payload.cv_rubric or {}, fast_tracked)
        complete = all(c["key"] in cv_rubric for c in _cv_rubric_for(fast_tracked))
        entry.update({
            "cv_rubric": cv_rubric,
            # Only a finished rubric has a score: a half-scored CV's running
            # total would read as a low score, not an unfinished one.
            "cv_score": sum(cv_rubric.values()) if complete else None,
            "cv_max": _cv_max(fast_tracked),
        })
    if "interview_rubric" in fields:
        interview_rubric = _checked_interview_rubric(payload.interview_rubric or {})
        complete = len(interview_rubric) == len(INTERVIEW_RUBRIC)
        entry.update({
            "interview_rubric": interview_rubric,
            "interview_score": sum(interview_rubric.values()) if complete else None,
            "interview_max": INTERVIEW_MAX,
        })
    if "note" in fields:
        entry["note"] = (payload.note or "").strip()[:NOTE_MAX_CHARS]
    entry["updated_at"] = _now()

    reviews[str(reviewer.id)] = entry
    await _save_review(user_id, str(reviewer.id), entry)
    return {"ok": True, "review": _review_summary(application, str(reviewer.id))}


@router.post("/admin/{user_id}/interview")
async def schedule_interview(user_id: str, payload: ScheduleInterview,
                              reviewer: User = Depends(require_live_reviewer)):
    """
    Schedule an interview: open to any reviewer, not just admins, since
    deciding *who* interviews someone is exactly the kind of call a Quant
    Analyst member should be able to make without needing an admin in the
    loop. Only once shortlisted. The time comes from the candidate's own
    availability, so it's scheduled straight away: nobody has to confirm it.
    Scheduling again (a different interviewer or time) replaces the old one
    and emails both people the new details.
    """
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    await _with_name(user_id, application)
    if application.get("status") != S_SHORTLISTED:
        raise HTTPException(400, "Only a shortlisted applicant can have an interview scheduled")

    reviewers_by_id = {r["id"]: r for r in await _list_reviewers()}
    interviewer = reviewers_by_id.get(payload.interviewer_id)
    if interviewer is None:
        raise HTTPException(400, "Choose a valid interviewer")

    when = payload.when
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    end = when + dt.timedelta(minutes=INTERVIEW_MINUTES)

    # A re-proposal (a different time for the same pending interview) moves
    # the existing Calendar event instead of minting a fresh Meet link and
    # leaving the old event stray on the calendar. Only with the same
    # interviewer, though: moving the event changes its time, not its guest
    # list, so a new interviewer would never be invited and the old one would
    # keep a slot they're no longer in. Then the old event goes and a fresh
    # one is made with the right people on it.
    previous = application.get("interview") or {}
    meet_link = previous.get("meet_link")
    gcal_event_id = previous.get("gcal_event_id")
    # What the .ics attachment needs to point at the real Calendar event.
    ics_identity = {k: previous.get(k) for k in ("gcal_ical_uid", "gcal_organizer", "gcal_sequence")}
    same_interviewer = previous.get("interviewer_id") == interviewer["id"]
    moved = False
    if gcal_event_id and same_interviewer:
        moved = await gcal.update_event_time(gcal_event_id, when, end)
        if isinstance(moved, dict):
            ics_identity["gcal_sequence"] = moved.get("sequence")
    elif gcal_event_id:
        await _cancel_interview_event(application)
    if not moved:
        created = await gcal.create_meet_event(
            summary=f"Alpha Fund interview with {application.get('full_name') or application.get('username')}",
            description=f"{application.get('programme') or 'Alpha Fund'} interview.",
            start=when, end=end,
            attendee_emails=(await _applicant_addresses(application)) + ([interviewer["email"]] if interviewer["email"] else []),
        )
        meet_link = created["meet_link"] if created else None
        gcal_event_id = created["event_id"] if created else None
        ics_identity = {
            "gcal_ical_uid": (created or {}).get("ical_uid"),
            "gcal_organizer": (created or {}).get("organizer_email"),
            "gcal_sequence": (created or {}).get("sequence"),
        }

    interview = {
        "interviewer_id": interviewer["id"],
        "interviewer_name": interviewer["name"],
        "interviewer_email": interviewer["email"],
        "message": (payload.message or "").strip()[:1000],
        "when": when,
        "status": INTERVIEW_CONFIRMED,
        "scheduled_by": reviewer.username,
        "scheduled_at": _now(),
        "meet_link": meet_link,
        "gcal_event_id": gcal_event_id,
        **ics_identity,
    }
    application["interview"] = interview
    application.pop("availability_reopened", None)   # booked: their availability is fixed again
    await _save(user_id, application)
    previous_when = _as_utc(previous.get("when"))
    rescheduled_from = previous_when if previous_when and previous_when != _as_utc(when) else None
    await _send_interview_scheduled_email(application, interview, rescheduled_from)
    return {"ok": True, "interview": interview}


async def _cancel_interview_event(application: dict) -> None:
    """Take the interview's Calendar event (and its Meet link) off the
    calendar, if it has one — on a rejection, a redo or a deletion, where the
    interview is no longer going to happen and a live invite would just
    mislead both sides. Not on accept: that interview has already been held.
    Best effort: a Google failure is logged and never blocks the decision."""
    event_id = (application.get("interview") or {}).get("gcal_event_id")
    if not event_id:
        return
    try:
        if not await gcal.delete_event(event_id):
            log.warning("applications: couldn't remove interview event %s", event_id)
    except Exception:
        log.exception("applications: failed to remove interview event %s", event_id)


# What a reminder says, by where the applicant is stuck. Nothing to send for
# a status with no gap to close (mid-assessment, already decided).
_REMINDER_COPY: Dict[str, Dict[str, str]] = {
    S_CV: {
        "subject": "Alpha Fund: finish the CV step of your application",
        "body": ("<p>You started an application to <strong>{programme}</strong>. Sign in to "
                 "finish the CV step of your application (upload or confirm your CV and add "
                 "your details), and you can carry straight on from there.</p>"),
        "cta": "Continue your application",
    },
    S_OA_READY: {
        "subject": "Alpha Fund: your assessment is ready when you are",
        "body": ("<p>Your CV is in for <strong>{programme}</strong>, and your {minutes}-minute "
                 "assessment is ready. There's no deadline on starting it, but once you do "
                 "it runs straight through in one sitting, so pick a quiet {minutes} minutes.</p>"),
        "cta": "Start the assessment",
    },
}


@router.post("/admin/{user_id}/remind")
async def remind(user_id: str, payload: RemindRequest, admin: User = Depends(require_admin)):
    """Nudge an applicant who has stalled before the CV or the OA step."""
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    await _with_name(user_id, application)

    status = application.get("status")
    copy = _REMINDER_COPY.get(status)
    if copy is None:
        raise HTTPException(
            400,
            "There's nothing to remind them about — they're mid-assessment, "
            "already submitted, or already decided.",
        )

    to = await _applicant_to(application)
    if not to:
        raise HTTPException(400, "This applicant has no email address on file")

    name = html.escape(application.get("full_name") or application.get("username") or "there")
    programme = html.escape(application.get("programme") or "the programme")
    body = f"<p>Hi {name},</p>" + copy["body"].format(programme=programme, minutes=SESSION_SECONDS // 60)
    if payload.note:
        body += (f'<p style="color:#555;">A note from the committee: '
                 f'{html.escape(payload.note.strip()[:400])}</p>')

    sent = await mailer.send_email(
        to=to, subject=copy["subject"], title="A nudge on your application",
        body_html=body, cta_label=copy["cta"], cta_url=await _apply_button_url(user_id, application),
    )
    if not sent:
        raise HTTPException(502, "Could not send the reminder — check the SMTP configuration")

    application["last_reminded_at"] = _now()
    application["last_reminded_by"] = admin.username
    await _save(user_id, application)
    return {"ok": True, "sent_to": to}


@router.post("/admin/{user_id}/confirm-email")
async def confirm_oxford_email(user_id: str, admin: User = Depends(require_admin)):
    """Mark the application's Oxford email as proven without a code, for
    someone whose codes never arrive (Oxford's mail filter holds them), and
    tell them at both their addresses that they can carry on."""
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    if not _needs_email_code(application):
        raise HTTPException(409, "That email is already confirmed")
    await _with_name(user_id, application)
    application["oxford_email_verified"] = True
    application["oxford_email_verified_at"] = _now()
    application["oxford_email_verified_by"] = admin.username
    application.pop("oxford_email_check", None)
    await _save(user_id, application)

    to = await _applicant_to(application)
    sent = False
    if to:
        name = html.escape(application.get("full_name") or application.get("username") or "there")
        programme = html.escape(application.get("programme") or "the programme")
        sent = await mailer.send_email(
            to=to, subject="Alpha Fund: your Oxford email is confirmed", title="You're all set to continue",
            body_html=(f"<p>Hi {name},</p><p>We've confirmed <strong>{html.escape(application['oxford_email'])}"
                       f"</strong> for your {programme} application, so you can carry on. Our confirmation codes "
                       f"to that address seem to have been held by a mail filter, so we've confirmed it for you.</p>"),
            cta_label="Continue your application", cta_url=await _apply_button_url(user_id, application),
        )
    return {"ok": True, "sent_to": to if sent else ""}


class ReopenRequest(BaseModel):
    email: str
    until: str   # YYYY-MM-DD: open until the end of that day, UK time


@router.post("/admin/reopen")
async def reopen_for(req: ReopenRequest, admin: User = Depends(require_admin)):
    """Let one person sign up or finish their application after the closing
    date, until the end of the given day. Nothing is emailed: the admin tells
    them (from an Oxford address, which actually arrives)."""
    email = (req.email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise HTTPException(400, "Enter their email address")
    try:
        day = dt.date.fromisoformat((req.until or "").strip())
    except ValueError:
        raise HTTPException(400, "Enter the last day they can apply, as YYYY-MM-DD")
    until = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0, 0), tzinfo=LONDON_TZ)
    if until <= _now():
        raise HTTPException(400, "That day has already ended")
    await db_module.db.collection(EXTENSIONS).document(email).set(
        {"email": email, "until": until, "by": admin.username, "created_at": _now()})
    return {"ok": True, "email": email, "until_label": _until_label(until)}


# Re-sending the shortlist email to everyone still to give availability:
# many first copies were held by Oxford's mail filter. Not anyone with an
# interview booked or held, or the committee has marked reject later or
# interviewed + waitlist.
_AVAILABILITY_REMINDER = {
    "subject": "Alpha Fund: you've been shortlisted for interview",
    "title": "Shortlisted for interview",
    "body": ("<p>Your <strong>{programme}</strong> application has been shortlisted for interview.</p>"
             "<p>We're sending this again because some of our earlier emails were held by university mail "
             "filters. Apologies if this is the first you've heard from us.</p>"
             "<p>Please enter your availability on the portal, for any time up to and including "
             "{last_day}, so the committee can schedule your interview.</p>"),
    "cta_label": "Enter your availability",
}


def _needs_availability_reminder(application: dict) -> bool:
    return (application.get("status") == S_SHORTLISTED and not application.get("availability")
            and not application.get("interview") and not application.get("reject_later")
            and not application.get("waitlist"))


@router.post("/admin/availability-reminder")
async def availability_reminder(dry_run: bool = False, admin: User = Depends(require_admin)):
    """Re-send the shortlist email, with an apology, to every shortlisted
    applicant who hasn't given availability. ``dry_run`` lists who would get
    it, sending nothing, for the confirmation before the real send."""
    due: List[Tuple[str, dict]] = []
    for uid, application in await live_applications():
        if _needs_availability_reminder(application):
            await _with_name(uid, application)
            due.append((uid, application))
    due.sort(key=lambda x: (x[1].get("full_name") or x[1].get("username") or "").lower())
    people = [{"user_id": uid, "name": a.get("full_name") or a.get("username") or uid,
               "programme": a.get("programme") or ""} for uid, a in due]
    if dry_run:
        return {"ok": True, "dry_run": True, "count": len(people), "people": people}

    last_day = AVAILABILITY_WINDOW_END
    last_day_label = f"{last_day.strftime('%A')} {last_day.day} {last_day.strftime('%B')}"
    gate = asyncio.Semaphore(BULK_EMAIL_CONCURRENCY)

    async def send_one(uid: str, application: dict) -> bool:
        to = await _applicant_to(application)
        if not to:
            return False
        name = html.escape(application.get("full_name") or application.get("username") or "there")
        body = f"<p>Hi {name},</p>" + _AVAILABILITY_REMINDER["body"].format(
            programme=html.escape(application.get("programme") or "the programme"), last_day=last_day_label)
        async with gate:
            ok = await mailer.send_email(
                to=to, subject=_AVAILABILITY_REMINDER["subject"], title=_AVAILABILITY_REMINDER["title"],
                body_html=body, cta_label=_AVAILABILITY_REMINDER["cta_label"],
                cta_url=await _apply_button_url(uid, application),
            )
        if ok:
            await db_module.db.collection(COLLECTION).document(uid).update({
                "availability_reminded_at": _now(), "availability_reminded_by": admin.username})
        return ok

    results = await asyncio.gather(*(send_one(uid, a) for uid, a in due))
    sent = [p["name"] for p, ok in zip(people, results) if ok]
    failed = [p["name"] for p, ok in zip(people, results) if not ok]
    return {"ok": True, "sent": sent, "failed": failed}


# ── Emailing applicants in bulk ────────────────────────────────────────────
# The admin page picks the recipients (by ticking people, or a category that
# ticks them) and writes the message; each person gets their own copy, sent
# from the fund's address, greeted by name wherever the message says so.
BULK_EMAIL_MAX_RECIPIENTS = 500
BULK_EMAIL_SUBJECT_MAX = 200
BULK_EMAIL_MESSAGE_MAX = 5000
BULK_EMAIL_CONCURRENCY = 4
BULK_EMAIL_LOG = "admin_emails"


def _bulk_email_html(message: str, first_name: str, full_name: str) -> str:
    """The admin's plain-text message as email HTML: escaped, a paragraph per
    blank-line-separated block, line breaks kept, and {first_name} / {name}
    filled in for this recipient."""
    text = html.escape(message.strip())
    text = text.replace("{first_name}", html.escape(first_name)).replace("{name}", html.escape(full_name))
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    return "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paragraphs)


@router.post("/admin/email")
async def email_applicants(req: BulkEmail, admin: User = Depends(require_admin)):
    """Send one message to every chosen applicant, each their own copy.

    Addresses come from the applications, never from the page, and anyone
    listed twice (or sharing an address) gets it once."""
    subject = " ".join((req.subject or "").split())
    message = (req.message or "").strip()
    if not subject or not message:
        raise HTTPException(400, "Write a subject and a message")
    if len(subject) > BULK_EMAIL_SUBJECT_MAX:
        raise HTTPException(400, f"Keep the subject under {BULK_EMAIL_SUBJECT_MAX} characters")
    if len(message) > BULK_EMAIL_MESSAGE_MAX:
        raise HTTPException(400, f"Keep the message under {BULK_EMAIL_MESSAGE_MAX} characters")
    user_ids = list(dict.fromkeys(u for u in req.user_ids if u))
    if not user_ids:
        raise HTTPException(400, "Choose at least one person to send it to")
    if len(user_ids) > BULK_EMAIL_MAX_RECIPIENTS:
        raise HTTPException(400, f"That's more than {BULK_EMAIL_MAX_RECIPIENTS} people at once")

    recipients: List[Tuple[str, dict]] = []
    skipped: List[str] = []
    seen: set = set()
    for uid in user_ids:
        application = await _load(uid)
        if application is None:
            skipped.append(uid)
            continue
        await _with_name(uid, application)
        addresses = [a.lower() for a in _all_applicant_addresses(application)]
        if not addresses:
            skipped.append(application.get("full_name") or application.get("username") or uid)
            continue
        if any(a in seen for a in addresses):
            continue
        seen.update(addresses)
        recipients.append((uid, application))

    gate = asyncio.Semaphore(BULK_EMAIL_CONCURRENCY)

    async def send_one(uid: str, application: dict) -> bool:
        full_name = (application.get("full_name") or "").strip()
        first_name = (application.get("first_name") or "").strip() or (full_name.split() or ["there"])[0]
        body = _bulk_email_html(message, first_name, full_name or first_name)
        to = await _applicant_to(application)
        async with gate:
            ok = await mailer.send_email(
                to=to,
                subject=subject, title=subject, body_html=body,
                cta_label="Go to your application" if req.button else None,
                cta_url=await _apply_button_url(uid, application) if req.button else None,
            )
        if ok:
            await db_module.db.collection(COLLECTION).document(uid).update({
                "last_emailed_at": _now(), "last_emailed_subject": subject,
            })
        return ok, to

    results = await asyncio.gather(*(send_one(uid, a) for uid, a in recipients))
    sent = [to for ok, to in results if ok]
    failed = [a.get("full_name") or a.get("username") or uid
              for (uid, a), (ok, _) in zip(recipients, results) if not ok]

    await db_module.db.collection(BULK_EMAIL_LOG).document(secrets.token_hex(8)).set({
        "sent_by": admin.username, "sent_at": _now(), "subject": subject, "message": message,
        "button": req.button, "recipients": [uid for uid, _ in recipients],
        "sent": len(sent), "failed": failed, "skipped": skipped,
    })
    if recipients and not sent:
        raise HTTPException(502, "Nothing could be sent. Check the email configuration.")
    return {"ok": True, "sent": len(sent), "failed": failed, "skipped": skipped}


# Email copy for each stage of the decision. Shortlisting isn't final, so its
# note is deliberately open — an interview is still to come.
_DECISION_COPY: Dict[str, Dict[str, str]] = {
    S_SHORTLISTED: {
        "subject": "Alpha Fund: you've been shortlisted for interview",
        "title": "Shortlisted for interview",
        "body": ("<p>Your <strong>{programme}</strong> application has been shortlisted.</p>"
                 "<p>Please enter your availability on the portal so the committee can schedule "
                 "an interview with you.</p>"),
        "cta_label": "Enter your availability",
        "cta_url": "/apply",
    },
    S_ACCEPTED: {
        "subject": "Alpha Fund: you're in",
        "title": "Application accepted",
        "body": ("<p>Congratulations! You've been accepted onto <strong>{programme}</strong>. "
                 "Welcome to Alpha Fund.</p>"
                 "<p>Please confirm your place on the platform to accept the offer.</p>"),
        "cta_label": "Confirm your place",
        "cta_url": "/apply",
    },
    S_REJECTED: {
        "subject": "Alpha Fund: an update on your application",
        "title": "Application decision",
        "body": ("<p>Thank you for applying to <strong>{programme}</strong>. On this occasion "
                 "we won't be taking your application further, but we'd encourage you to keep "
                 "playing and apply again in a future round.</p>"),
    },
}

# The Bootcamp offer letter. Bootcamp-specific (the curriculum, the six
# Sunday sessions), so an Analyst acceptance keeps the short note above. Its
# button signs straight into the applicant's account, where they confirm
# (or decline) the place.
_OFFER_ITEMS = (
    "Access to our quantitative curriculum, shaped by input from quant researchers and hedge fund managers",
    "Mentorship by committee members to guide you through your applications and technical preparation",
    "Socials with your bootcamp cohort",
    "Opportunity to work in a team on a quantitative research project or trading strategy and present "
    "directly to senior OAF executives",
    "Priority attendance opportunities for our sponsor and speaker events",
    "Automatic consideration for the HT\u201927 Quant Analyst role to work on live quantitative strategies "
    "for our portfolio",
)
_BOOTCAMP_OFFER = {
    "subject": "Alpha Fund: your offer for the 2026 {programme} Programme \U0001F389",
    "title": "Congratulations! \U0001F389",
    "body": (
        "<p>Thank you for taking the time to interview with us. It was great meeting you, and we really "
        "enjoyed our conversation. We believe you are a strong fit for us, and we would love to have you "
        "on board.</p>"
        '<div style="background:#eef6fc;border-left:4px solid #1B75BC;padding:14px 16px;margin:20px 0;'
        'font-size:16px;line-height:1.5;">Our committee was impressed by your performance and would like to '
        "extend an offer for our <strong>2026 {programme} Programme</strong>!</div>"
        '<p style="margin-bottom:8px;"><strong>This term, you can look forward to:</strong></p>'
        '<ul style="margin:0 0 20px;padding-left:20px;">'
        + "".join(f'<li style="margin:0 0 8px;">{item}</li>' for item in _OFFER_ITEMS)
        + "</ul>"
        "<p>Acceptance of this offer is contingent on your <strong>attendance at all six sessions</strong>, "
        "as well as completing a <strong>mini group project and presentation</strong> at term\u2019s end. "
        "The programme will start in <strong>Week 2</strong> and will consist of <strong>2-hour lectures on "
        "Sunday afternoons</strong>.</p>"
        "<p>Should you have any conflicting offers, please reach out to let us know, provided you can still "
        "commit around 3 hours a week total to our sessions and tasks.</p>"
        "<p>Please confirm your acceptance of the offer on the platform, and we look forward to seeing you "
        "at the Bootcamp! More information on the sessions will follow soon.</p>"
    ),
    "cta_label": "Confirm your place",
    "cta_url": "/apply",
}


# The Analyst offer letter. Their role starts this term (Michaelmas); the
# team strategy pitches, which are the core of the year, run in Hilary.
_ANALYST_DOES = (
    "Work in a team to develop and pitch a quantitative trading strategy in one of several categories: "
    "equities/futures, options, macro, stat arb or ML-based strategies (categories may be updated closer "
    "to the time)",
    "Research, build and test your strategy on a centralised backtesting platform used by all teams",
    "Gain hands-on experience taking a quant strategy from idea to polished pitch",
    "Have the option to join our existing quant dev team building the backtesting platform, if you're "
    "interested in quant development",
)
_ANALYST_TIMELINE = (
    ("Kick-off, start of HT (mid-January):", "teams form and begin researching and building their strategies"),
    ("Internal pitch, mid-HT (mid-February):", "teams present their progress to the society for feedback "
                                               "before refining their work"),
    ("External pitch, end of HT (March):", "teams deliver a final in-person pitch to an external audience"),
)
_ANALYST_OFFER = {
    "subject": "Alpha Fund: your offer to join as a {programme} \U0001F389",
    "title": "Congratulations! \U0001F389",
    "body": (
        "<p>Thank you for taking the time to interview with us. It was great meeting you, and we really "
        "enjoyed our conversation. We believe you are a strong fit for us, and we would love to have you "
        "on board.</p>"
        '<div style="background:#eef6fc;border-left:4px solid #1B75BC;padding:14px 16px;margin:20px 0;'
        'font-size:16px;line-height:1.5;">Our committee was impressed by your performance and would like to '
        "extend an offer to join us as a <strong>{programme}, starting this term (Michaelmas 2026)</strong>!</div>"
        "<p>You'll be a {programme} from this term. In <strong>Michaelmas</strong>, you can join OAF socials "
        "and events hosted by our sponsors. Our team-based strategy pitches then run through "
        '<strong>Hilary Term</strong>, where you will:</p>'
        '<ul style="margin:0 0 20px;padding-left:20px;">'
        + "".join(f'<li style="margin:0 0 8px;">{item}</li>' for item in _ANALYST_DOES)
        + "</ul>"
        '<p style="margin-bottom:8px;"><strong>The pitch timeline, Hilary Term:</strong></p>'
        '<ul style="margin:0 0 20px;padding-left:20px;">'
        + "".join(f'<li style="margin:0 0 8px;"><strong>{when}</strong> {what}</li>' for when, what in _ANALYST_TIMELINE)
        + "</ul>"
        "<p>Should you have any conflicting offers, please reach out to let us know.</p>"
        "<p>Please confirm your acceptance of the offer on the platform, and we look forward to working with "
        "you! More information on this term will follow soon.</p>"
    ),
    "cta_label": "Confirm your place",
    "cta_url": "/apply",
}


# Analyst rejections read "next cycle" rather than "a future round" — Analyst
# recruiting genuinely runs in cycles, unlike Bootcamp, which is the more
# casual/rolling track.
_REJECTED_BODY_ANALYST = (
    "<p>Thank you for applying to <strong>{programme}</strong>. On this occasion "
    "we won't be taking your application further, but we'd encourage you to apply "
    "again in the next cycle.</p>"
)


async def _send_decision_email(application: dict, status: str, uid: Optional[str] = None,
                               note: Optional[str] = None, note_by: str = "") -> None:
    to = await _applicant_to(application)
    copy = _DECISION_COPY.get(status)
    if not to or not copy:
        return
    name = html.escape(application.get("full_name") or application.get("username") or "there")
    programme = application.get("programme") or "the programme"
    if status == S_ACCEPTED and programme in mb.BOOTCAMP_MEMBERSHIPS:
        copy = {**_BOOTCAMP_OFFER, "subject": _BOOTCAMP_OFFER["subject"].format(programme=programme)}
    elif status == S_ACCEPTED and programme in mb.ANALYST_MEMBERSHIPS:
        copy = {**_ANALYST_OFFER, "subject": _ANALYST_OFFER["subject"].format(programme=programme)}
    body_template = copy["body"]
    if status == S_REJECTED and programme in mb.ANALYST_MEMBERSHIPS:
        body_template = _REJECTED_BODY_ANALYST
    body = f"<p>Hi {name},</p>" + body_template.format(programme=html.escape(programme))
    if note and note.strip():
        body += ('<div style="border-left:3px solid #1B75BC;background:#f3f7fb;padding:10px 14px;margin:18px 0;">'
                 f'<div style="font-size:12px;color:#555;margin-bottom:4px;">A note from {html.escape(note_by or "the committee")}</div>'
                 f'{_paragraphs_html(note)}</div>')
    cta_url = copy.get("cta_url")
    await mailer.send_email(
        to=to, subject=copy["subject"], title=copy["title"], body_html=body,
        cta_label=copy.get("cta_label"),
        cta_url=(await _apply_button_url(uid, application) if cta_url == "/apply" else f"{BASE_URL}{cta_url}")
        if cta_url else None,
    )


# ── Interview scheduling ─────────────────────────────────────────────────────
# Stored in UTC (an absolute instant), shown in London time in every email —
# the availability grid candidates and analysts both work from is already in
# London hours, so a proposal or confirmation email showing a different zone
# would just be confusing. The .ics attachment always carries the raw UTC
# timestamp regardless, so each recipient's own calendar still localises it
# correctly no matter what the email text says.

def _fmt_when(when: dt.datetime) -> str:
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return when.astimezone(LONDON_TZ).strftime("%a %d %b %Y, %H:%M") + " London"


def _build_interview_ics(application: dict, interview: dict) -> bytes:
    """The one calendar invite both the proposal and the confirmation emails
    attach — built fresh each time so a re-proposed time (a different slot
    overwriting a pending one) produces its own invite rather than reusing a
    stale one, and SEQUENCE:0 is fine either way since each carries a UID
    derived from the actual start time."""
    candidate_name = application.get("full_name") or application.get("username") or "Candidate"
    interviewer_name = interview.get("interviewer_name") or "Interviewer"
    interviewer_email = interview.get("interviewer_email") or ""
    candidate_to = application.get("oxford_email") or application.get("email") or ""
    programme = application.get("programme") or "the programme"
    when = interview["when"]
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    end = when + dt.timedelta(minutes=INTERVIEW_MINUTES)
    meet_link = interview.get("meet_link")
    description = f"{programme} interview with {interviewer_name}."
    if meet_link:
        description += f"\nJoin with Google Meet: {meet_link}"
    common = dict(
        summary=f"Alpha Fund interview with {candidate_name}",
        description=description,
        start=when, end=end,
        attendee_name=candidate_name, attendee_email=candidate_to,
        location=meet_link or "Online, details to follow",
    )
    if interview.get("gcal_ical_uid") and interview.get("gcal_organizer"):
        # The real Calendar event: its own UID, organised by the account whose
        # calendar it's on, with both people as guests (they already are, on
        # Google's side). That's what lets Gmail's card load the event and
        # offer to add it, rather than "Unable to load event".
        return mailer.build_ics_invite(
            uid=interview["gcal_ical_uid"], uid_domain=None,
            organizer_name="Alpha Fund", organizer_email=interview["gcal_organizer"],
            more_attendees=[(interviewer_name, interviewer_email)],
            sequence=interview.get("gcal_sequence") or 0,
            **common,
        )
    # No Calendar event behind it (Google not connected, or an interview
    # scheduled before this was recorded). Published rather than sent as a
    # request: there's no organiser's calendar for a mail client to look the
    # event up on, so it's offered as a plain event to add.
    return mailer.build_ics_invite(
        uid=f"interview-{application.get('user_id')}-{int(when.timestamp())}",
        organizer_name=interviewer_name, organizer_email=interviewer_email or mailer.sender() or "",
        method="PUBLISH",
        **common,
    )


def _meet_block(interview: dict) -> str:
    """The "Meeting link" line, when there is one. The link comes from
    Google, but it's escaped all the same — it lands inside an attribute."""
    link = interview.get("meet_link")
    if not link:
        return ""
    link = html.escape(link)
    return f'<p><strong>Meeting link:</strong> <a href="{link}">{link}</a></p>'


async def _send_interview_scheduled_email(application: dict, interview: dict,
                                         rescheduled_from: Optional[dt.datetime] = None) -> None:
    """One email to the candidate with the interviewer cc'd: the time, the
    Meet link and each other's contact, plus the calendar invite. A shared
    thread rather than two copies, so a reply-all from either side reaches
    the other directly if anything needs to change."""
    candidate_addresses = await _applicant_addresses(application)
    candidate_to = ", ".join(candidate_addresses)
    interviewer_email = interview.get("interviewer_email") or ""
    to = candidate_to or interviewer_email
    if not to:
        return
    cc = (interviewer_email if (candidate_to and interviewer_email and interviewer_email.lower()
          not in (a.lower() for a in candidate_addresses)) else None)

    # Every value below is user- or reviewer-entered (names, the note, an
    # email address), escaped so none of it can become markup in an email
    # sent from our own address.
    candidate_name = html.escape(application.get("full_name") or application.get("username") or "Candidate")
    interviewer_name = html.escape(interview.get("interviewer_name") or "Interviewer")
    programme = html.escape(application.get("programme") or "the programme")
    when = _fmt_when(interview["when"])
    contact = lambda addr: (f'<a href="mailto:{html.escape(addr)}">{html.escape(addr)}</a>'
                            if addr else "no email on file")
    note_block = ""
    if interview.get("message"):
        note_block = (f'<p style="color:#555;">A note from {interviewer_name}: '
                      f'&ldquo;{html.escape(interview["message"])}&rdquo;</p>')
    moved = (f"<p>This replaces the earlier time of {_fmt_when(rescheduled_from)}.</p>"
             if rescheduled_from else "")
    body = (
        f"<p>Hi {candidate_name} and {interviewer_name},</p>"
        f"<p>The <strong>{programme}</strong> interview is scheduled for "
        f"<strong>{when}</strong>. There's nothing to confirm.</p>"
        f"{moved}"
        f"{_meet_block(interview)}"
        f"<p><strong>Candidate:</strong> {candidate_name}, {', '.join(contact(a) for a in candidate_addresses) or contact('')}<br>"
        f"<strong>Interviewer:</strong> {interviewer_name}, {contact(interviewer_email)}</p>"
        f"{note_block}"
        f"<p>A calendar invite is attached. If anything needs to change, reply all to this "
        f"email to sort it out with each other directly.</p>"
    )
    await mailer.send_email(
        to=to, cc=cc,
        subject=f"Alpha Fund interview {'moved to' if rescheduled_from else 'scheduled for'} {when}",
        title="Interview rescheduled" if rescheduled_from else "Interview scheduled",
        body_html=body,
        ics=_build_interview_ics(application, interview),
    )


@router.post("/admin/{user_id}/decide")
async def decide(user_id: str, payload: Decision, reviewer: User = Depends(require_live_reviewer)):
    """
    Move an application to shortlisted, accepted or rejected.

    Open to any reviewer, same as scoring a CV or proposing an interview
    time — an Analyst member can shortlist, accept or reject on their own.
    The client is expected to make Accept a deliberately heavier click (its
    own confirmation, checking they actually have approval) since it's the
    one call here that grants membership and can't be walked back from this
    page, but that's a UI safeguard, not an authorization boundary — every
    decision is attributed (``shortlisted_by`` / ``decided_by``) and visible
    to every reviewer, which is the real check on a bad call.

    Shortlisting is the interview stage: a submitted application can be
    shortlisted or rejected outright, but can only be *accepted* once it has
    been shortlisted — the interview is the chance to actually meet someone
    before the fund commits to them. Rejecting is available at either point,
    since not everyone who applies gets an interview. Accepting sets the
    member's programme; each transition emails the applicant.
    """
    if payload.decision not in ("shortlist", "auto_shortlist", "accept", "reject"):
        raise HTTPException(400, "Decision must be shortlist, auto_shortlist, accept or reject")

    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    await _with_name(user_id, application)
    status = application.get("status")

    if payload.decision == "shortlist":
        if status != S_SUBMITTED:
            raise await _already_decided(application)
        application["status"] = S_SHORTLISTED
        application["shortlisted_at"] = _now()
        application["shortlisted_by"] = reviewer.username
    elif payload.decision == "auto_shortlist":
        # Meets one of the automatic criteria, so it goes to interview
        # without needing a CV score. Which criterion, and the details that
        # back it up, are recorded for checking at interview.
        if status != S_SUBMITTED:
            raise await _already_decided(application)
        if payload.reason not in AUTO_SHORTLIST_REASONS:
            raise HTTPException(400, "Choose which automatic shortlist criterion they meet")
        details = (payload.note or "").strip()[:500]
        if payload.reason == "finance_internship" and not details:
            raise HTTPException(400, "Note the internship's key details (firm, role, duration, responsibilities) "
                                     "so they can be checked at interview")
        application["status"] = S_SHORTLISTED
        application["shortlisted_at"] = _now()
        application["shortlisted_by"] = reviewer.username
        application["auto_shortlist"] = {
            "reason": payload.reason, "label": AUTO_SHORTLIST_REASONS[payload.reason],
            "details": details, "by": reviewer.username, "at": _now(),
        }
    elif payload.decision == "accept":
        if status in (S_ACCEPTED, S_REJECTED):
            raise await _already_decided(application)
        if status != S_SHORTLISTED:
            raise HTTPException(400, "Shortlist the applicant and hold the interview before accepting")
        application["status"] = S_ACCEPTED
        application["decided_at"] = _now()
        application["decided_by"] = reviewer.username
    else:  # reject
        if status not in (S_SUBMITTED, S_SHORTLISTED):
            raise await _already_decided(application)
        application["status"] = S_REJECTED
        application["decided_at"] = _now()
        application["decided_by"] = reviewer.username

    note = (payload.message or "").strip()
    if len(note) > PERSONAL_NOTE_MAX:
        raise HTTPException(400, f"Keep the note under {PERSONAL_NOTE_MAX} characters")
    note_by = await _reviewer_name(reviewer) if note else ""
    if note:
        application["decision_message"] = {"decision": application["status"], "text": note,
                                           "by": reviewer.username, "by_name": note_by, "at": _now()}
    await _save(user_id, application)
    await _send_decision_email(application, application["status"], user_id, note=note, note_by=note_by)
    if application["status"] == S_REJECTED:
        await _cancel_interview_event(application)

    # Accepting makes the offer; the membership itself comes when they
    # confirm their place with the button on the platform (respond_to_offer).
    return {"ok": True, "status": application["status"]}


@router.post("/admin/{user_id}/message")
async def message_applicant(user_id: str, req: ApplicantMessage, reviewer: User = Depends(require_live_reviewer)):
    """Email one applicant a message a reviewer has written, from the fund's
    address, signed with the reviewer's name. Every message is kept on the
    application so the other reviewers can see what was said."""
    text = (req.message or "").strip()
    if not text:
        raise HTTPException(400, "Write a message")
    if len(text) > APPLICANT_MESSAGE_MAX:
        raise HTTPException(400, f"Keep the message under {APPLICANT_MESSAGE_MAX} characters")
    subject = " ".join((req.subject or "").split())[:200] or MESSAGE_SUBJECT_DEFAULT
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    await _with_name(user_id, application)
    to = await _applicant_to(application)
    if not to:
        raise HTTPException(400, "This applicant has no email address on file")
    by_name = await _reviewer_name(reviewer)
    first = ((application.get("full_name") or "").split() or [application.get("username") or "there"])[0]
    body = (f"<p>Hi {html.escape(first)},</p>{_paragraphs_html(text)}"
            f"<p>{html.escape(by_name)}<br>Oxford Alpha Fund</p>")
    sent = await mailer.send_email(to=to, subject=subject, title=subject, body_html=body)
    if not sent:
        raise HTTPException(502, "The email didn't send. Try again in a minute.")
    messages = list(application.get("messages") or [])
    messages.append({"subject": subject, "text": text, "by": reviewer.username, "by_name": by_name, "at": _now()})
    application["messages"] = messages[-MESSAGES_KEPT:]
    await _save(user_id, application)
    return {"ok": True, "sent_to": to}


async def _by_on(username: Optional[str], at) -> str:
    """" by Warren on 14 Oct, 17:57" for an action someone already took."""
    _, by_username, _ = await _people() if username else ({}, {}, set())
    when = _as_utc(at)
    return ((f" by {by_username.get(username) or username}" if username else "")
            + (f" on {when.astimezone(LONDON_TZ).strftime('%d %b, %H:%M').lstrip('0')}" if when else ""))


async def _already_decided(application: Dict[str, Any]) -> HTTPException:
    """409 for a decision on an application that has moved on since the
    reviewer's page was loaded (usually another reviewer got there first)."""
    status = application.get("status")
    if status == S_SHORTLISTED:
        detail = "Already shortlisted" + await _by_on(application.get("shortlisted_by"), application.get("shortlisted_at"))
    elif status in (S_ACCEPTED, S_REJECTED):
        detail = f"Already {status}" + await _by_on(application.get("decided_by"), application.get("decided_at"))
    else:
        detail = "Their application has changed since this page was loaded"
    return HTTPException(409, detail + ". Their card has been refreshed to show it.")


async def _grant_membership(uid: str, programme: Optional[str]) -> None:
    if programme in mb.MEMBERSHIPS:
        legacy = {v: k for k, v in mb.LEGACY_TRACK_TO_MEMBERSHIP.items()}.get(programme, "")
        await db_module.db.collection("users").document(uid).update({"membership": programme, "track": legacy})


# ── Moving an Analyst applicant to Bootcamp ─────────────────────────────────
# A reviewer can decide someone who applied for Analyst is a better fit for the
# matching Bootcamp. Only the programme changes: CV, answers, scores and any
# interview carry over, and accepting them later grants the Bootcamp tier.
# The applicant is emailed straight away, and the card keeps who moved them
# and when, so whoever interviews them knows it happened.
BOOTCAMP_FOR_ANALYST = {
    mb.M_QUANT_ANALYST: mb.M_QUANT_BOOTCAMP,
    mb.M_FUND_ANALYST: mb.M_FUND_BOOTCAMP,
}
# ...and the other way: a Bootcamp applicant strong enough for Analyst.
ANALYST_FOR_BOOTCAMP = {bootcamp: analyst for analyst, bootcamp in BOOTCAMP_FOR_ANALYST.items()}

_MOVED_NEXT_STEP = {
    S_SUBMITTED: "The committee will review it as a {to} application and get back to you soon.",
    S_SHORTLISTED: "You're still shortlisted for interview, and we're happy to talk the change "
                   "through with you then.",
}


def _moved_to_analyst_email(application: dict, moved_from: str, moved_to: str) -> Dict[str, str]:
    """The Bootcamp-to-Analyst counterpart of _moved_to_bootcamp_email."""
    return _moved_to_bootcamp_email(application, moved_from, moved_to,
                                    why="a better fit for your experience")


def _moved_to_bootcamp_email(application: dict, moved_from: str, moved_to: str,
                             why: str = "the right place for you to start with us") -> Dict[str, str]:
    """The email an applicant gets when their application is moved. Kept
    separate from sending so the wording can be checked on its own."""
    name = html.escape(application.get("full_name") or application.get("username") or "there")
    old, new = html.escape(moved_from), html.escape(moved_to)
    next_step = _MOVED_NEXT_STEP[application["status"]].format(to=new)
    return {
        "subject": f"Alpha Fund: your application has moved to {moved_to}",
        "title": "Your application has moved",
        "body_html": (
            f"<p>Hi {name},</p>"
            f"<p>Thank you for applying to <strong>{old}</strong>. Having reviewed your "
            f"application, the committee has moved it to <strong>{new}</strong>, which we "
            f"think is {why}.</p>"
            f"<p>Everything you've submitted carries over, so there's nothing you need to do "
            f"again. {next_step}</p>"
            f"<p>If you have any questions, just reply to this email.</p>"
        ),
        "cta_label": "View your application",
        "cta_url": f"{BASE_URL}/apply",
    }


@router.post("/admin/{user_id}/move-to-bootcamp")
async def move_to_bootcamp(user_id: str, reviewer: User = Depends(require_live_reviewer)):
    """
    Move an Analyst application to the matching Bootcamp, and email them.

    Open to any reviewer, like every other decision on this page; the
    review page asks for confirmation first. Only while the application is
    still undecided (submitted or shortlisted).
    """
    return await _move_programme(user_id, reviewer, BOOTCAMP_FOR_ANALYST, "moved_to_bootcamp",
                                 _moved_to_bootcamp_email, "Only an Analyst application can be moved to Bootcamp")


@router.post("/admin/{user_id}/move-to-analyst")
async def move_to_analyst(user_id: str, reviewer: User = Depends(require_live_reviewer)):
    """Move a Bootcamp application to the matching Analyst track, and email
    them. The mirror of move_to_bootcamp, on the same terms."""
    return await _move_programme(user_id, reviewer, ANALYST_FOR_BOOTCAMP, "moved_to_analyst",
                                 _moved_to_analyst_email, "Only a Bootcamp application can be moved to Analyst")


async def _move_programme(user_id: str, reviewer: User, mapping: Dict[str, str], record_key: str,
                          make_email, wrong_programme: str) -> Dict[str, Any]:
    """Switch an undecided application's programme (CV, answers, scores and
    any interview carry over), record who did it, and email the applicant."""
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    moved_from = application.get("programme")
    moved_to = mapping.get(moved_from)
    if moved_to is None:
        done = application.get(record_key) or {}
        if done.get("to") == moved_from:       # someone else already made this move
            raise HTTPException(409, f"Already moved to {moved_from}" + await _by_on(done.get("by"), done.get("at"))
                                + ". Their card has been refreshed to show it.")
        raise HTTPException(400, wrong_programme)
    if application.get("status") not in (S_SUBMITTED, S_SHORTLISTED):
        raise await _already_decided(application)
    if mb.membership_of(await _user_data(user_id)) == moved_to:
        raise HTTPException(400, f"They're already a {moved_to} member")
    await _with_name(user_id, application)

    application["programme"] = moved_to
    application[record_key] = {"from": moved_from, "to": moved_to, "by": reviewer.username, "at": _now()}
    await _save(user_id, application)

    to = await _applicant_to(application)
    if to:
        email = make_email(application, moved_from, moved_to)
        email["cta_url"] = await _apply_button_url(user_id, application)
        await mailer.send_email(to=to, **email)
    return {"ok": True, "programme": moved_to}


@router.post("/internal/close-unfinished", include_in_schema=False)
async def close_unfinished(request: Request, dry_run: bool = False):
    """Reject every application not submitted by the closing date, and email
    each one. Called by Cloud Scheduler with the X-Job-Token header; refuses to
    run before the deadline. ``dry_run`` lists who it would reject, changing
    and sending nothing."""
    if not CLOSE_JOB_TOKEN or not secrets.compare_digest(request.headers.get("x-job-token", ""), CLOSE_JOB_TOKEN):
        raise HTTPException(403, "Not allowed")
    if _now() < STARTED_APPLICATIONS_CLOSE and not dry_run:
        raise HTTPException(400, "Applications haven't closed yet")
    rejected, still_sitting, failed = [], [], []
    for uid, application in await live_applications():
        if application.get("status") == S_OA_ACTIVE:
            await _resolve_and_notify(uid, application)        # a sitting that has run out becomes submitted
            if application.get("status") == S_OA_ACTIVE:
                still_sitting.append(application.get("full_name") or application.get("username"))
                continue
        if application.get("status") not in (S_CV, S_OA_READY):
            continue
        redone = _as_utc(application.get("redone_at"))
        if redone and redone >= STARTED_APPLICATIONS_CLOSE:
            continue                                            # an admin reset them after the close: theirs to finish
        until = await _extension_until(application.get("email"), application.get("oxford_email"))
        if until and _now() < until:
            continue                                            # reopened for them by an admin
        await _with_name(uid, application)
        name = application.get("full_name") or application.get("username") or ""
        rejected.append(name)
        if dry_run:
            continue
        application.update({"status": S_REJECTED, "decided_at": _now(), "decided_by": "closing date",
                            "closed_unsubmitted": True})
        await _save(uid, application)
        to = application.get("email") if application.get("oxford_email_verified") is False else await _applicant_to(application)
        if to:
            programme = html.escape(application.get("programme") or "the programme")
            body = (f"<p>Hi {html.escape(application.get('full_name') or 'there')},</p>"
                    + _CLOSED_UNSUBMITTED["body"].format(programme=programme))
            if not await mailer.send_email(to=to, subject=_CLOSED_UNSUBMITTED["subject"],
                                           title=_CLOSED_UNSUBMITTED["title"], body_html=body):
                failed.append(name)
    return {"ok": True, "dry_run": dry_run, "rejected": len(rejected), "names": rejected,
            "still_sitting": still_sitting, "email_failed": failed}


# ── Interviewed + waitlist ──────────────────────────────────────────────────
# A reviewer's marker for someone who has been interviewed and is being held
# on the waitlist rather than accepted or rejected yet. Internal only: the
# candidate isn't emailed and the status stays "shortlisted". It shows as an
# orange tag on the summary row and card so every reviewer can see it.
class WaitlistMark(BaseModel):
    on: bool = True


@router.post("/admin/{user_id}/waitlist")
async def mark_waitlist(user_id: str, payload: WaitlistMark, reviewer: User = Depends(require_live_reviewer)):
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    if application.get("status") != S_SHORTLISTED:
        raise HTTPException(400, "Only a shortlisted candidate can be put on the waitlist")
    value = {"by": reviewer.username, "at": _now()} if payload.on else None
    patch: Dict[str, Any] = {"waitlist": value}
    if payload.on:
        patch["reject_later"] = None          # one or the other, never both
    await db_module.db.collection(COLLECTION).document(user_id).update(patch)
    return {"ok": True, "waitlisted": payload.on}


@router.post("/admin/{user_id}/reject-later")
async def mark_reject_later(user_id: str, payload: WaitlistMark, reviewer: User = Depends(require_live_reviewer)):
    """A reminder to reject this candidate later, without rejecting them now.
    Internal only, like the waitlist marker: nobody is emailed and the status
    doesn't change. For any undecided application (submitted or shortlisted)."""
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    if application.get("status") not in (S_SUBMITTED, S_SHORTLISTED):
        raise HTTPException(400, "Only an undecided application can be marked to reject later")
    value = {"by": reviewer.username, "at": _now()} if payload.on else None
    patch: Dict[str, Any] = {"reject_later": value}
    if payload.on:
        patch["waitlist"] = None
    await db_module.db.collection(COLLECTION).document(user_id).update(patch)
    return {"ok": True, "reject_later": payload.on}


# ── Asking for more interview availability ──────────────────────────────────
# When a shortlisted candidate's slots don't line up with any interviewer, a
# reviewer can ask for more. One email, with a button straight to their
# availability grid; the card records each request, so everyone can see it
# was asked and whether they've updated since.
class AvailabilityRequest(BaseModel):
    note: Optional[str] = None


def _more_availability_email(application: dict, note: Optional[str], rebooking: bool = False) -> Dict[str, str]:
    name = html.escape(application.get("full_name") or application.get("username") or "there")
    programme = html.escape(application.get("programme") or "the programme")
    if rebooking:
        ask = (f"<p>We'd like to find a new time for your <strong>{programme}</strong> interview. Could you "
               f"update your availability with the times you could make?</p>")
    elif application.get("availability"):
        ask = (f"<p>Thank you for sending your availability for your <strong>{programme}</strong> interview. "
               f"We're having trouble finding a time that works with our interviewers, so could you add any "
               f"more slots you could make?</p>")
    else:
        ask = (f"<p>We haven't received your availability for your <strong>{programme}</strong> interview "
               f"yet. Could you add the times you could make, so we can schedule it?</p>")
    body = (f"<p>Hi {name},</p>{ask}"
            f"<p>Just tick any times you're free on the availability grid; it saves automatically. "
            f"Times are shown in London time.</p>")
    if note and note.strip():
        body += f'<p style="color:#555;">A note from the committee: {html.escape(note.strip()[:400])}</p>'
    return {
        "subject": "Alpha Fund: could you add more interview availability?",
        "title": "More interview availability",
        "body_html": body,
        "cta_label": "Add more availability",
        "cta_url": f"{BASE_URL}/apply",
    }


@router.post("/admin/{user_id}/request-availability")
async def request_more_availability(user_id: str, payload: AvailabilityRequest,
                                    reviewer: User = Depends(require_live_reviewer)):
    """Email a shortlisted candidate asking for more interview availability.
    Open to any reviewer. For someone whose interview is already booked (a
    no-show, a clash), it also reopens their availability grid until an
    interview is booked again; the current booking stays until then."""
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    if application.get("status") != S_SHORTLISTED:
        raise HTTPException(400, "Only a shortlisted candidate can be asked for availability")
    booked = (application.get("interview") or {}).get("status") == INTERVIEW_CONFIRMED
    await _with_name(user_id, application)
    to = await _applicant_to(application)
    if not to:
        raise HTTPException(400, "This applicant has no email address on file")
    email = _more_availability_email(application, payload.note, rebooking=booked)
    email["cta_url"] = await _apply_button_url(user_id, application)
    if not await mailer.send_email(to=to, **email):
        raise HTTPException(502, "Couldn't send the email. Check the email configuration.")
    requests = list(application.get("availability_requests") or [])
    requests.append({"by": reviewer.username, "at": _now(), "note": (payload.note or "").strip()[:400]})
    patch: Dict[str, Any] = {"availability_requests": requests}
    if booked:
        patch["availability_reopened"] = True
    await db_module.db.collection(COLLECTION).document(user_id).update(patch)
    return {"ok": True, "reopened": booked}


# Everything an OA sitting produces — cleared on redo so the applicant lands
# back on "your assessment is ready" with a genuinely blank slate. Identity,
# CV and the programme they applied for are deliberately not in this list.
_OA_PRODUCED_FIELDS = (
    "oa", "flags", "reviews", "submitted_at", "confirmation_sent_at",
    "shortlisted_at", "shortlisted_by", "decided_at", "decided_by", "decision_note",
    "interview", "availability", "availability_updated_at",
)


@router.post("/admin/{user_id}/redo")
async def redo_application(user_id: str, admin: User = Depends(require_admin)):
    """
    Let an applicant sit the assessment again, from a clean slate.

    For the rare case that deserves an exception to "one attempt" — a
    technical failure during the sitting, or the committee wants another
    look before deciding. Everything the previous sitting produced (answers,
    written response, reviewer scores, any shortlist/decision) is cleared;
    their CV, programme choice and Oxford email stay exactly as they were,
    so they land back on "your assessment is ready" rather than having to
    reapply from scratch. If they had already been accepted, their granted
    membership is *not* reverted automatically — that's a separate call for
    an admin to make deliberately.
    """
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    if application.get("status") in (S_CV, S_OA_READY):
        raise HTTPException(400, "They haven't started the assessment yet — nothing to redo")

    await _cancel_interview_event(application)
    if application.get("event_ticket") == EVENT_TICKET_FAST_TRACK:
        # A redo sends them through the written assessment, which a
        # Fast-Track application never had. Left as fast_track, the review
        # page and export would keep saying "no written assessment" and hide
        # the answers they're about to write — so the application now reads
        # as the ordinary route, with the original ticket kept for the record.
        application["redo_previous_ticket"] = EVENT_TICKET_FAST_TRACK
        application["event_ticket"] = EVENT_TICKET_GENERAL

    for field in _OA_PRODUCED_FIELDS:
        application.pop(field, None)
    application["status"] = S_OA_READY if application.get("cv_blob_path") else S_CV
    application["flags"] = _empty_flags()
    application["redone_at"] = _now()
    application["redone_by"] = admin.username
    await _save(user_id, application)
    return {"ok": True, "status": application["status"]}


@router.delete("/admin/{user_id}")
async def delete_application(user_id: str, admin: User = Depends(require_admin)):
    """
    Remove an application from the record entirely.

    Unlike redo, there is nothing left afterward — the CV snapshot, every
    answer, every reviewer's score and any decision are gone, and the person
    would need to start a fresh application to appear here again. The
    uploaded CV file itself lives on their profile, not here, so this does
    not touch it.

    A Fast-Track place goes with it: their event sign-up moves to General
    attendance, so they're still registered for the event and the place is
    free for someone else.
    """
    application = await _load(user_id)
    if application is None:
        raise HTTPException(404, "No such application")
    await _cancel_interview_event(application)
    await db_module.db.collection(COLLECTION).document(user_id).delete()
    released = await outreach.release_fast_track(user_id)
    return {"ok": True, "fast_track_released": released}
