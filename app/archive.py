"""Archives: a finished cycle, frozen, for admins only.
====================================================

When a Bootcamp and its application round are over, their reviewer-only data
is moved here: every application (with the reviewers' scores and comments and
the decision), and the Bootcamp's judging (each Analyst's score sheets and
notes, the withdrawn ones, the accept/reject flags, the groups and the
attendance), plus the final ranking as it stood.

``archives/<key>`` holds the summary (counts, the ranking, the groups); each
collection is copied whole under it, document for document, and checked
against the original before anything live changes. Then:

* each live application is marked ``archived: <key>``. It stays where it is,
  because it is also the applicant's own record, but it leaves the review page
  and only admins can open it (applications.require_live_reviewer);
* the live judging collections are emptied, and judging is closed
  (bootcamp.JUDGING_OPEN), ready for the next cohort.

Admins see an archive at /admin/archive/<key>.
"""

from __future__ import annotations

import datetime as dt
import logging
from pathlib import Path
from typing import Any, Dict, List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.templating import Jinja2Templates

from app import applications as ap
from app import bootcamp as bc
from app import db as db_module
from app.admin import require_admin
from app.models import User

log = logging.getLogger("alphabook.archive")

ARCHIVES = "archives"
# archive subcollection -> the live collection it's a copy of
COPIES = {
    "applications": ap.COLLECTION,
    "judging_scores": bc.SCORES,
    "judging_scores_withdrawn": bc.WITHDRAWN,
    "judging_decisions": bc.DECISIONS,
    "groups": bc.PROJECTS,
    "attendance": bc.ATTENDANCE,
}
# Emptied once the copy checks out: judging starts afresh with the next cohort.
# (Groups and attendance stay: the Bootcamp page still shows them.)
CLEARED = ("judging_scores", "judging_scores_withdrawn", "judging_decisions")
BATCH = 400

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


async def _all(path) -> Dict[str, Dict[str, Any]]:
    return {d.id: d.to_dict() or {} for d in await path.get()}


async def _write(writes: List[tuple]) -> None:
    """(ref, data) pairs, set in batches."""
    for i in range(0, len(writes), BATCH):
        batch = db_module.db.batch()
        for ref, data in writes[i:i + BATCH]:
            batch.set(ref, data)
        await batch.commit()


def _summary(live: Dict[str, Dict[str, Dict[str, Any]]], people: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """The Bootcamp's ranking and groups as they stand, with names."""
    roster = {uid: {k: m[k] for k in ("name", "email", "current", "converted")} for uid, m in people.items()}
    registers = {sid: dict((d.get("marks") or {})) for sid, d in live["attendance"].items()}
    attendance = bc.attendance_percents(registers)
    projects = {pid: p for pid, p in live["groups"].items() if p.get("members")}
    scores = list(live["judging_scores"].values())
    table = bc.judging_table(projects, scores, roster, live["judging_decisions"], attendance)
    labels = {s["key"]: f"{s['day_label']}, {s['time']}" for s in bc.presentation_slots()}
    groups = []
    for pid, p in projects.items():
        slot = (p.get("presentation") or {}).get("slot")
        groups.append({"id": pid, "name": p.get("name") or "", "slot": slot, "slot_label": labels.get(slot, ""),
                       "team": table["groups"][pid]["team"],
                       "members": [{"uid": u, "name": roster.get(u, {}).get("name", "?"), "attendance": attendance.get(u),
                                    "converted": bool(roster.get(u, {}).get("converted"))}
                                   for u in p.get("members") or []]})
    groups.sort(key=lambda g: (g["slot"] or "~", g["name"].lower()))
    return {"ranking": table["ranking"], "groups": groups, "weights": bc.FINAL_WEIGHTS,
            "names": {uid: m["name"] for uid, m in people.items()}}


async def build(key: str, title: str, by: str) -> Dict[str, Any]:
    """Copy everything into archives/<key> and check every document. Nothing
    live changes. Safe to run again: it overwrites the copy."""
    root = db_module.db.collection(ARCHIVES).document(key)
    live = {sub: await _all(db_module.db.collection(coll)) for sub, coll in COPIES.items()}
    people = await bc._people()
    summary = _summary(live, people)
    counts = {sub: len(docs) for sub, docs in live.items()}
    await _write([(root.collection(sub).document(doc_id), data)
                  for sub, docs in live.items() for doc_id, data in docs.items()])
    for sub, docs in live.items():                    # check every copy against its original
        copied = await _all(root.collection(sub))
        missing = [d for d in docs if d not in copied]
        changed = [d for d in docs if d in copied and copied[d] != docs[d]]
        if missing or changed:
            raise RuntimeError(f"archive {key}/{sub}: {len(missing)} missing, {len(changed)} different")
    await root.set({"key": key, "title": title, "archived_at": _now(), "archived_by": by, "counts": counts,
                    "verified": True, **summary})
    return counts


async def retire(key: str) -> Dict[str, int]:
    """After build(): mark the live applications archived and empty the live
    judging collections. Refuses unless the archive was built and checked."""
    root = db_module.db.collection(ARCHIVES).document(key)
    snap = await root.get()
    if not snap.exists or not (snap.to_dict() or {}).get("verified"):
        raise RuntimeError(f"archive {key} hasn't been built and checked")
    archived = await _all(root.collection("applications"))
    live = db_module.db.collection(ap.COLLECTION)
    uids = list(archived)
    for i in range(0, len(uids), BATCH):
        batch = db_module.db.batch()
        for u in uids[i:i + BATCH]:
            batch.update(live.document(u), {ap.ARCHIVED: key})
        await batch.commit()
    marked = len(uids)
    cleared = 0
    for sub in CLEARED:
        coll = db_module.db.collection(COPIES[sub])
        docs = await _all(coll)
        copied = await _all(root.collection(sub))
        if any(d not in copied for d in docs):
            raise RuntimeError(f"{COPIES[sub]} has documents the archive doesn't; not clearing it")
        for i in range(0, len(docs), BATCH):
            batch = db_module.db.batch()
            for d in list(docs)[i:i + BATCH]:
                batch.delete(coll.document(d))
            await batch.commit()
        cleared += len(docs)
    bc._bootcamp_cache.clear()
    await root.update({"retired_at": _now(), "applications_marked": marked, "judging_cleared": cleared})
    return {"applications_marked": marked, "judging_cleared": cleared}


async def listing() -> List[Dict[str, Any]]:
    """Every archive, newest first (admins only: callers check)."""
    rows = []
    for d in await db_module.db.collection(ARCHIVES).get():
        a = d.to_dict() or {}
        rows.append({"key": d.id, "title": a.get("title") or d.id, "archived_at": a.get("archived_at"),
                     "url": f"/admin/archive/{d.id}"})
    rows.sort(key=lambda r: r["archived_at"] or _now(), reverse=True)
    return jsonable_encoder(rows)


async def _meta(key: str) -> Dict[str, Any]:
    snap = await db_module.db.collection(ARCHIVES).document(key).get()
    if not snap.exists:
        raise HTTPException(404, "No such archive")
    return snap.to_dict() or {}


# ── Admin pages ──────────────────────────────────────────────────────────────

def _review_entry(e: Dict[str, Any]) -> Dict[str, Any]:
    return {k: e.get(k) for k in ("reviewer_name", "cv_score", "cv_max", "cv_rubric", "interview_score",
                                  "interview_max", "interview_rubric", "note", "updated_at")}


def _application_row(r: Dict[str, Any]) -> Dict[str, Any]:
    review = r["review"]
    interview = r.get("interview") or {}
    return {
        **{k: r.get(k) for k in ("rank", "user_id", "username", "full_name", "email", "oxford_email", "college",
                                 "degree", "year_of_study", "programme", "status", "decided_by", "decided_at",
                                 "decision_note", "submitted_at", "shortlisted_by", "cv_rank_score", "combined_score",
                                 "motivation_text", "estimation_text", "offer_response", "cv_uploaded",
                                 "is_fast_tracked")},
        "review": {**{k: review.get(k) for k in ("count", "cv_avg", "cv_max", "interview_avg", "interview_max",
                                                 "cv_n", "interview_n")},
                   "entries": [_review_entry(e) for e in review.get("entries") or []]},
        "interview": {k: interview.get(k) for k in ("status", "when", "interviewer_name")} if interview else None,
    }


@router.get("/admin/archive/{key}", include_in_schema=False)
async def archive_page(key: str, request: Request, admin: User = Depends(require_admin)):
    meta = await _meta(key)
    return templates.TemplateResponse("archive.html", {
        "request": request, "app_name": "AlphaBook", "key": key, "title": meta.get("title") or key,
        "archived_at": meta.get("archived_at")})


@router.get("/admin/archive/{key}/data")
async def archive_data(key: str, admin: User = Depends(require_admin)):
    """Everything in one archive, for its page."""
    meta = await _meta(key)
    root = db_module.db.collection(ARCHIVES).document(key)
    apps = await _all(root.collection("applications"))
    rows = await ap._ranked_rows(str(admin.id), archived=list(apps.items()))
    sheets = list((await _all(root.collection("judging_scores"))).values())
    withdrawn = list((await _all(root.collection("judging_scores_withdrawn"))).values())
    decisions = await _all(root.collection("judging_decisions"))
    names = meta.get("names") or {}

    def sheet(s: Dict[str, Any]) -> Dict[str, Any]:
        return {"project_id": s.get("project_id"), "analyst_name": s.get("analyst_name") or "",
                **{k: s.get(k) for k in bc.RUBRIC}, "team": bc.team_score(s) if bc.has_rubric(s) else None,
                "individual": s.get("individual") or {}, "overall": s.get("overall") or {},
                "comment": s.get("comment") or "", "updated_at": s.get("updated_at"),
                "withdrawn_at": s.get("withdrawn_at")}
    return jsonable_encoder({
        "key": key, "title": meta.get("title"), "archived_at": meta.get("archived_at"),
        "archived_by": meta.get("archived_by"), "counts": meta.get("counts"),
        "applications": [_application_row(r) for r in rows],
        "ranking": meta.get("ranking") or [], "groups": meta.get("groups") or [], "weights": meta.get("weights"),
        "rubric": [{"key": k, "label": v[1]} for k, v in bc.RUBRIC.items()],
        "sheets": [sheet(s) for s in sorted(sheets, key=lambda s: (s.get("project_id") or "", s.get("analyst_name") or ""))],
        "withdrawn": [sheet(s) for s in withdrawn],
        "flag_history": {uid: [{**h, "name": names.get(uid, uid)} for h in d.get("history") or []]
                         for uid, d in decisions.items()},
        "names": names,
    })


@router.get("/admin/archive/{key}/applications.xlsx", include_in_schema=False)
async def archive_spreadsheet(key: str, admin: User = Depends(require_admin)):
    """The review page's spreadsheet, for the archived applications."""
    await _meta(key)
    apps = await _all(db_module.db.collection(ARCHIVES).document(key).collection("applications"))
    rows = await ap._ranked_rows(str(admin.id), archived=list(apps.items()))
    return ap.export_workbook(rows, f"{key}_applications.xlsx")
