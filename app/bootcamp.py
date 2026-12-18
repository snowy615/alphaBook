"""
The Bootcamp board: lectures and announcements for Bootcamp members.
====================================================================

A page of its own (/bootcamp) that only the Bootcamp sees. Analysts (and
admins) write it: they post lectures and announcements, attach the
materials (slides, notebooks, problem sheets), and can edit or delete any
post. Bootcamp members read it and download the materials. Everyone else,
general members included, is turned away, and nothing on it is linked for
them.

Who's who comes from the membership on the account (membership.py): it's
set to the Bootcamp when someone accepts their offer, so the people who see
this board are the same ones who see the session schedule on /apply.

An Analyst can also email a post to the whole Bootcamp (each member at the
addresses they get application emails at, less any they've opted out of).
The server only has CPU while it's answering a request, so the page sends
it in batches of a few, one request each; the post keeps who has been
emailed, so a send that's interrupted picks up where it stopped and nobody
gets it twice.

Files can be viewed without downloading. PDFs, images and plain text open
in the browser itself. Browsers can't show PowerPoint, Word or Excel, so
those open in Microsoft's free Office viewer, which has to fetch the file
itself: it gets a link to just that file, signed by the server and good for
VIEW_LINK_SECONDS (it can't sign anyone in, and it works for nothing else).

Storage: one ``bootcamp_posts`` document per post, its attachments listed on
it; the files themselves go in the storage bucket under
``bootcamp/{post_id}/{file_id}/``. Downloads are streamed through the server,
so the bucket stays private and every download is checked against the
membership at the time.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import io
import re
import secrets
import string
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from jose import JWTError, jwt
from fastapi.templating import Jinja2Templates
from google.cloud.firestore_v1.base_query import FieldFilter
from pydantic import BaseModel, Field

from app import db as db_module
from app import gcal
from app import mailer
from app import membership as mb
from app.applications import (
    BASE_URL, COLLECTION as APPLICATIONS, LONDON_TZ, _fmt_when, _meet_block, bootcamp_schedule,
)
from app.auth import ALGORITHM, SECRET_KEY, current_user_cached
from app.models import User

router = APIRouter(prefix="/bootcamp", tags=["bootcamp"])
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))

POSTS = "bootcamp_posts"
KIND_LECTURE, KIND_ANNOUNCEMENT = "lecture", "announcement"
KINDS = (KIND_LECTURE, KIND_ANNOUNCEMENT)
TITLE_MAX = 150
BODY_MAX = 10_000
FILES_PER_POST = 20
# Cloud Run takes requests up to 32 MB; leave room for the form around the file.
FILE_MAX_BYTES = 25 * 1024 * 1024
# What a lecture's materials tend to be. Anything else is refused rather
# than stored and handed out to forty people.
ALLOWED_EXTENSIONS = {
    "pdf", "ppt", "pptx", "key", "doc", "docx", "xls", "xlsx", "csv", "txt", "md",
    "ipynb", "py", "r", "zip", "png", "jpg", "jpeg", "gif",
}

# Viewing in the browser: what the browser shows itself (and as what), and
# what goes to Microsoft's Office viewer, which takes files up to these sizes.
TEXT = "text/plain; charset=utf-8"
INLINE_TYPES = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
                "gif": "image/gif", "txt": TEXT, "md": TEXT, "csv": TEXT, "py": TEXT, "r": TEXT}
OFFICE_MAX_BYTES = {"ppt": 10, "pptx": 10, "doc": 10, "docx": 10, "xls": 5, "xlsx": 5}
OFFICE_VIEWER = "https://view.officeapps.live.com/op/view.aspx?src="
VIEW_LINK_SECONDS = 15 * 60
# Downloads and in-browser views come straight from storage through a signed
# link this long-lived: much faster than passing through this server.
DIRECT_LINK_SECONDS = 5 * 60

ACCESS_EDITOR, ACCESS_READER = "editor", "reader"
EMAIL_BATCH = 8                 # emails per request, well inside the hosting timeout


# ── Who can see and write it ─────────────────────────────────────────────────

# ── Reads, kept few ──────────────────────────────────────────────────────────
# Every request checks who's asking, and several need the whole Bootcamp. The
# first is one small read, kept for a minute; the second is one query for
# just the Bootcamp's accounts (a few fields each) plus one batched read of
# just their Oxford emails, kept for five minutes, never a scan of every
# account and application.
PROFILE_SECONDS = 60
BOOTCAMP_SECONDS = 300
_profile_cache: Dict[tuple, tuple] = {}
_bootcamp_cache: Dict[int, tuple] = {}


async def _profile(uid: str) -> Dict[str, Any]:
    """This person's membership and name, at most a minute old."""
    key, now = (id(db_module.db), uid), time.monotonic()
    hit = _profile_cache.get(key)
    if hit and now - hit[0] < PROFILE_SECONDS:
        return hit[1]
    doc = await db_module.db.collection("users").document(uid).get()
    data = (doc.to_dict() or {}) if doc.exists else {}
    profile = {"membership": mb.membership_of(data), "name": (data.get("full_name") or "").strip()}
    _profile_cache[key] = (now, profile)
    return profile


USER_FIELDS = ["full_name", "username", "email", "membership", "track", "email_opt_out"]


async def _recorded() -> set:
    """Everyone the Bootcamp's records mention: in a group (or asking to
    join one), marked on a register, or flagged by an Analyst."""
    projects, registers, decisions = await asyncio.gather(_all_projects(), _registers(), _decisions())
    uids = set(decisions)
    for p in projects.values():
        uids.update(p.get("members") or [], p.get("requests") or {})
    for marks in registers.values():
        uids.update(marks)
    return uids


async def _people() -> Dict[str, Dict[str, Any]]:
    """Everyone who is or was in the Bootcamp: uid -> name, first name, Oxford
    email (or the account's), and the To line for emailing them (their
    addresses, less any they've opted out of). ``current`` is whether they're
    in it now; ``converted``, whether they were and are an Analyst now. People
    who moved on keep their name everywhere. At most five minutes old."""
    key, now = id(db_module.db), time.monotonic()
    hit = _bootcamp_cache.get(key)
    if hit and now - hit[0] < BOOTCAMP_SECONDS:
        return hit[1]
    users = db_module.db.collection("users")
    query = users.where(filter=FieldFilter("membership", "in", sorted(mb.BOOTCAMP_MEMBERSHIPS)))
    docs, recorded = await asyncio.gather(query.select(USER_FIELDS).get(), _recorded())
    accounts = {d.id: (d.to_dict() or {}) for d in docs}
    accounts = {uid: u for uid, u in accounts.items() if mb.membership_of(u) in mb.BOOTCAMP_MEMBERSHIPS}
    current = set(accounts)
    moved_on = [users.document(uid) for uid in sorted(recorded - current)]
    if moved_on:
        async for snap in db_module.db.get_all(moved_on, field_paths=USER_FIELDS):
            if snap.exists:
                accounts[snap.id] = snap.to_dict() or {}
    oxford_of: Dict[str, str] = {}
    if accounts:
        refs = [db_module.db.collection(APPLICATIONS).document(uid) for uid in accounts]
        async for snap in db_module.db.get_all(refs, field_paths=["oxford_email"]):
            if snap.exists:
                oxford_of[snap.id] = (snap.to_dict() or {}).get("oxford_email") or ""
    out: Dict[str, Dict[str, Any]] = {}
    for uid, u in accounts.items():
        addresses: List[str] = []
        for a in (oxford_of.get(uid) or "", u.get("email") or ""):
            a = a.strip()
            if a and a.lower() not in (x.lower() for x in addresses):
                addresses.append(a)
        name = (u.get("full_name") or "").strip() or u.get("username") or uid
        out[uid] = {"name": name, "first": name.split()[0], "email": addresses[0] if addresses else "",
                    "to": ", ".join(mailer.apply_preferences(addresses, u.get("email_opt_out"))) if addresses else "",
                    "current": uid in current,
                    "converted": uid not in current and mb.membership_of(u) in mb.ANALYST_MEMBERSHIPS}
    _bootcamp_cache[key] = (now, out)
    return out


async def _bootcamp() -> Dict[str, Dict[str, Any]]:
    """Only the people in the Bootcamp now (who its emails go to)."""
    return {uid: m for uid, m in (await _people()).items() if m["current"]}


async def access_of(user: Optional[User]) -> Optional[str]:
    """editor (admins and Analyst members), reader (Bootcamp members), or
    None for everyone else."""
    if user is None:
        return None
    if user.is_admin:
        return ACCESS_EDITOR
    membership = (await _profile(str(user.id)))["membership"]
    if membership in mb.ANALYST_MEMBERSHIPS:
        return ACCESS_EDITOR
    if membership in mb.BOOTCAMP_MEMBERSHIPS:
        return ACCESS_READER
    return None


async def require_reader(user: User = Depends(current_user_cached)) -> User:
    if await access_of(user) is None:
        raise HTTPException(403, "The Bootcamp page is for Bootcamp members and the Analysts who run it")
    return user


async def require_editor(user: User = Depends(current_user_cached)) -> User:
    if await access_of(user) != ACCESS_EDITOR:
        raise HTTPException(403, "Only Analysts can post on the Bootcamp page")
    return user


# Judging the mini-projects is open to every Analyst while a Bootcamp is being
# judged. Bootcamp 2026's judging is over and archived (app/archive.py), so
# it's locked: every Analyst still sees the Judging page, read-only, but no
# one (admins included) can score, withdraw or flag. Set True for the next
# cohort's judging (after clearing the collections: see archive.py).
JUDGING_OPEN = False


async def require_judging_reader(user: User = Depends(current_user_cached)) -> User:
    """Who can open the Judging page: every Analyst (and admin), locked or not."""
    if await access_of(user) != ACCESS_EDITOR:
        raise HTTPException(403, "Judging is for Analysts.")
    return user


async def require_judge(user: User = Depends(current_user_cached)) -> User:
    """Who can change judging: an Analyst, and only while it's open."""
    await require_judging_reader(user)
    if not JUDGING_OPEN:
        raise HTTPException(403, "Judging is locked for now.")
    return user


# ── Helpers ──────────────────────────────────────────────────────────────────

def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _iso(value: Any) -> Optional[str]:
    return value.isoformat() if isinstance(value, dt.datetime) else None


async def _name_of(user: User) -> str:
    return (await _profile(str(user.id)))["name"] or user.username


async def _load(post_id: str) -> tuple:
    ref = db_module.db.collection(POSTS).document(post_id)
    doc = await ref.get()
    if not doc.exists:
        raise HTTPException(404, "No such post")
    return ref, doc.to_dict() or {}


def _email_summary(post: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    e = post.get("email")
    if not e:
        return None
    return {"sent": len(e.get("sent") or []), "failed": len(e.get("failed") or []), "total": e.get("total") or 0,
            "done": bool(e.get("finished_at")), "at": _iso(e.get("finished_at") or e.get("started_at")),
            "by_name": e.get("by_name") or ""}


def _view(post_id: str, post: Dict[str, Any], editor: bool = False) -> Dict[str, Any]:
    return {
        **({"email": _email_summary(post)} if editor else {}),
        "id": post_id, "kind": post.get("kind") or KIND_ANNOUNCEMENT,
        "title": post.get("title") or "", "body": post.get("body") or "",
        "author_name": post.get("author_name") or "",
        "created_at": _iso(post.get("created_at")), "updated_at": _iso(post.get("updated_at")),
        "updated_by_name": post.get("updated_by_name") or "",
        "files": [{**{k: f.get(k) for k in ("id", "name", "size", "content_type")},
                   "view": viewer_of(f.get("name") or "", f.get("size") or 0)} for f in post.get("files") or []],
    }


_UNSAFE = re.compile(r"[^A-Za-z0-9._ ()+-]+")


def _safe_name(name: str) -> str:
    """A file name fit for a storage path and a download header: no folders,
    no odd characters, not too long, extension kept."""
    base = (name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    base = _UNSAFE.sub("_", base).strip(" ._") or "file"
    if len(base) > 120:
        stem, dot, ext = base.rpartition(".")
        base = (stem[:110] + dot + ext) if dot else base[:120]
    return base


def _extension(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def viewer_of(name: str, size: int) -> Optional[str]:
    """How a file can be viewed without downloading it: "browser", "office"
    (Microsoft's viewer), or None (download only: zips, notebooks, and Office
    files too big for the viewer)."""
    ext = _extension(name)
    if ext in INLINE_TYPES:
        return "browser"
    if ext in OFFICE_MAX_BYTES and size <= OFFICE_MAX_BYTES[ext] * 1024 * 1024:
        return "office"
    return None


def _view_token(post_id: str, file_id: str) -> str:
    """A link for one file, for a short while. No "sub", so it can't sign
    anyone in; sign-in tokens have no "bv", so they can't open files."""
    exp = _now() + dt.timedelta(seconds=VIEW_LINK_SECONDS)
    return jwt.encode({"bv": f"{post_id}/{file_id}", "exp": exp}, SECRET_KEY, algorithm=ALGORITHM)


def _file_response(entry: Dict[str, Any], data: bytes, inline: bool) -> StreamingResponse:
    name = entry.get("name") or "file"
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
    inline_type = INLINE_TYPES.get(_extension(name)) if inline else None
    disposition = "inline" if inline else "attachment"
    return StreamingResponse(
        io.BytesIO(data), media_type=inline_type or entry.get("content_type") or "application/octet-stream",
        headers={"Content-Disposition": f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
                 "X-Content-Type-Options": "nosniff",
                 # Not kept by the browser: on a shared computer the next person to
                 # sign in mustn't be handed it from the cache.
                 "Cache-Control": "no-store"},
    )


# ── Pages ────────────────────────────────────────────────────────────────────

@router.get("", include_in_schema=False)
async def bootcamp_page(request: Request):
    """The page itself; what's on it (and whether you may see it) comes from
    /bootcamp/posts, so a general member gets a polite no, not the posts."""
    return templates.TemplateResponse("bootcamp.html", {"request": request, "app_name": "AlphaBook"})


# ── API ──────────────────────────────────────────────────────────────────────

@router.get("/access")
async def my_access(user: User = Depends(current_user_cached)):
    """Whether to show this person the Bootcamp link, and as what."""
    return {"access": await access_of(user)}


@router.get("/posts")
async def list_posts(user: User = Depends(require_reader)):
    """Every post, newest first, with the session schedule for the top of the page."""
    editor = await access_of(user) == ACCESS_EDITOR
    docs, members = await asyncio.gather(db_module.db.collection(POSTS).get(),
                                         _members() if editor else asyncio.sleep(0, {}))
    posts = [_view(d.id, d.to_dict() or {}, editor) for d in docs]
    posts.sort(key=lambda p: p["created_at"] or "", reverse=True)
    out = {"can_edit": editor, "posts": posts, "sessions": bootcamp_schedule(),
           "can_judge": editor, "judging_locked": not JUDGING_OPEN}
    if editor:
        out["member_count"] = len(members)
    if user.is_admin:                      # archived Bootcamps (app/archive.py), admins only
        from app import archive
        out["past"] = await archive.listing()
    return out


class PostIn(BaseModel):
    kind: str = KIND_ANNOUNCEMENT
    title: str
    body: str = ""


def _checked(req: PostIn) -> Dict[str, str]:
    if req.kind not in KINDS:
        raise HTTPException(400, "A post is a lecture or an announcement")
    title = " ".join((req.title or "").split())
    if not title:
        raise HTTPException(400, "Give it a title")
    if len(title) > TITLE_MAX:
        raise HTTPException(400, f"Keep the title under {TITLE_MAX} characters")
    body = (req.body or "").strip()
    if len(body) > BODY_MAX:
        raise HTTPException(400, f"Keep the post under {BODY_MAX:,} characters")
    return {"kind": req.kind, "title": title, "body": body}


@router.post("/posts")
async def create_post(req: PostIn, user: User = Depends(require_editor)):
    post = {**_checked(req), "files": [], "created_at": _now(), "created_by": str(user.id),
            "author_name": await _name_of(user)}
    ref = db_module.db.collection(POSTS).document()
    await ref.set(post)
    return {"ok": True, "post": _view(ref.id, post, True)}


@router.put("/posts/{post_id}")
async def update_post(post_id: str, req: PostIn, user: User = Depends(require_editor)):
    """Any Analyst can edit any post; the last edit is shown with who made it."""
    ref, post = await _load(post_id)
    change = {**_checked(req), "updated_at": _now(), "updated_by": str(user.id),
              "updated_by_name": await _name_of(user)}
    await ref.update(change)
    post.update(change)
    return {"ok": True, "post": _view(post_id, post, True)}


def _delete_blobs(paths: List[str]) -> None:
    for path in paths:
        try:
            db_module.bucket.blob(path).delete()
        except Exception:
            pass        # already gone; the post is what matters


@router.delete("/posts/{post_id}")
async def delete_post(post_id: str, user: User = Depends(require_editor)):
    ref, post = await _load(post_id)
    paths = [f["blob"] for f in post.get("files") or [] if f.get("blob")]
    if paths and db_module.bucket:
        await asyncio.to_thread(_delete_blobs, paths)
    await ref.delete()
    return {"ok": True}


@router.post("/posts/{post_id}/files")
async def attach_file(post_id: str, file: UploadFile = File(...), user: User = Depends(require_editor)):
    """Attach one file to a post (slides, a notebook, a problem sheet)."""
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")
    ref, post = await _load(post_id)
    files = list(post.get("files") or [])
    if len(files) >= FILES_PER_POST:
        raise HTTPException(400, f"A post can have up to {FILES_PER_POST} files")
    name = _safe_name(file.filename or "")
    if _extension(name) not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, "That kind of file can't be attached. Slides, documents, spreadsheets, notebooks, "
                                 "code, images and zips are fine.")
    content = await file.read(FILE_MAX_BYTES + 1)
    if len(content) > FILE_MAX_BYTES:
        raise HTTPException(400, f"Files can be up to {FILE_MAX_BYTES // (1024 * 1024)} MB")
    if not content:
        raise HTTPException(400, "That file is empty")
    file_id = uuid.uuid4().hex[:12]
    blob_path = f"bootcamp/{post_id}/{file_id}/{name}"
    content_type = file.content_type or "application/octet-stream"
    await asyncio.to_thread(db_module.bucket.blob(blob_path).upload_from_string, content, content_type=content_type)
    entry = {"id": file_id, "name": name, "size": len(content), "content_type": content_type, "blob": blob_path,
             "uploaded_at": _now(), "uploaded_by": str(user.id)}
    files.append(entry)
    await ref.update({"files": files})
    post["files"] = files
    return {"ok": True, "post": _view(post_id, post, True)}


@router.delete("/posts/{post_id}/files/{file_id}")
async def remove_file(post_id: str, file_id: str, user: User = Depends(require_editor)):
    ref, post = await _load(post_id)
    files = list(post.get("files") or [])
    gone = [f for f in files if f.get("id") == file_id]
    if not gone:
        raise HTTPException(404, "No such file")
    files = [f for f in files if f.get("id") != file_id]
    await ref.update({"files": files})
    if db_module.bucket and gone[0].get("blob"):
        await asyncio.to_thread(_delete_blobs, [gone[0]["blob"]])
    post["files"] = files
    return {"ok": True, "post": _view(post_id, post, True)}


def _signed_url(entry: Dict[str, Any], inline: bool) -> Optional[str]:
    """A short-lived link straight to the file in storage, saying how the
    browser should treat it; None where the credentials can't sign (then the
    file is streamed through here instead)."""
    name = entry.get("name") or "file"
    ascii_name = name.encode("ascii", "replace").decode().replace('"', "_")
    inline_type = INLINE_TYPES.get(_extension(name)) if inline else None
    try:
        return db_module.bucket.blob(entry["blob"]).generate_signed_url(
            version="v4", method="GET", expiration=dt.timedelta(seconds=DIRECT_LINK_SECONDS),
            response_disposition=f"{'inline' if inline_type else 'attachment'}; filename=\"{ascii_name}\"; "
                                 f"filename*=UTF-8''{quote(name)}",
            **({"response_type": inline_type} if inline_type else {}))
    except Exception:
        return None


async def _entry(post_id: str, file_id: str) -> Dict[str, Any]:
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")
    _, post = await _load(post_id)
    entry = next((f for f in post.get("files") or [] if f.get("id") == file_id), None)
    if entry is None:
        raise HTTPException(404, "No such file")
    return entry


def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


async def _file(post_id: str, file_id: str) -> tuple:
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")
    _, post = await _load(post_id)
    entry = next((f for f in post.get("files") or [] if f.get("id") == file_id), None)
    if entry is None:
        raise HTTPException(404, "No such file")
    data = await asyncio.to_thread(db_module.bucket.blob(entry["blob"]).download_as_bytes)
    return entry, data


@router.get("/posts/{post_id}/files/{file_id}", include_in_schema=False)
async def download_file(post_id: str, file_id: str, inline: bool = False, user: User = Depends(require_reader)):
    """Download one attachment, checked against the membership now; with
    ?inline=1, show it in the browser instead if the browser can."""
    entry = await _entry(post_id, file_id)
    url = _signed_url(entry, inline)
    if url:
        return _no_store(RedirectResponse(url, status_code=303))
    data = await asyncio.to_thread(db_module.bucket.blob(entry["blob"]).download_as_bytes)
    return _file_response(entry, data, inline)


@router.get("/posts/{post_id}/files/{file_id}/view", include_in_schema=False)
async def view_file(post_id: str, file_id: str, user: User = Depends(require_reader)):
    """Open a file to read without downloading it: in the browser itself, or
    in Microsoft's Office viewer through a short-lived link to just this file."""
    _, post = await _load(post_id)
    entry = next((f for f in post.get("files") or [] if f.get("id") == file_id), None)
    if entry is None:
        raise HTTPException(404, "No such file")
    how = viewer_of(entry.get("name") or "", entry.get("size") or 0)
    if how == "browser":
        url = _signed_url(entry, inline=True) if db_module.bucket else None
        return _no_store(RedirectResponse(
            url or f"/bootcamp/posts/{quote(post_id)}/files/{quote(file_id)}?inline=1", status_code=303))
    if how == "office":
        src = f"{BASE_URL}/bootcamp/shared/{_view_token(post_id, file_id)}/{quote(entry.get('name') or 'file')}"
        return RedirectResponse(OFFICE_VIEWER + quote(src, safe=""), status_code=303)
    raise HTTPException(400, "That file can't be opened in the browser: download it instead")


@router.get("/shared/{token}/{name}", include_in_schema=False)
async def shared_file(token: str, name: str):
    """The file behind a view link, for the Office viewer to fetch. Only with
    a valid, unexpired link made for this one file."""
    try:
        claim = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]).get("bv") or ""
    except JWTError:
        claim = ""
    post_id, _, file_id = claim.partition("/")
    if not post_id or not file_id:
        raise HTTPException(404, "This link has expired. Open the file again from the Bootcamp page.")
    if post_id.startswith(SUBMISSION_CLAIM):
        _, project = await _load_project(post_id[len(SUBMISSION_CLAIM):])
        entry = _submission_entry(project, file_id)
        data = await asyncio.to_thread(db_module.bucket.blob(entry["blob"]).download_as_bytes)
        return _file_response(entry, data, inline=True)
    entry, data = await _file(post_id, file_id)
    return _file_response(entry, data, inline=True)


# ── Emailing a post to the Bootcamp ──────────────────────────────────────────

_email_locks: Dict[str, asyncio.Lock] = {}


async def _members() -> Dict[str, Dict[str, Any]]:
    """Every Bootcamp member who can be emailed: uid -> first name and To line."""
    return {uid: {"first": m["first"], "to": m["to"]} for uid, m in (await _bootcamp()).items() if m["to"]}


def _linked(text_html: str) -> str:
    return re.sub(r"https?://[^\s<]+[^\s<.,;:!?)]", lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', text_html)


def _post_email(post: Dict[str, Any], first: str) -> Dict[str, str]:
    kind = "New lecture" if post.get("kind") == KIND_LECTURE else "Announcement"
    blocks = [b.strip() for b in re.split(r"\n\s*\n", html.escape(post.get("body") or "")) if b.strip()]
    body = f"<p>Hi {html.escape(first)},</p>"
    body += f"<p><strong>{html.escape(post.get('title') or '')}</strong></p>"
    body += "".join(f"<p>{_linked(b).replace(chr(10), '<br>')}</p>" for b in blocks)
    files = post.get("files") or []
    if files:
        body += ("<p>Materials (download them on the Bootcamp page): "
                 + ", ".join(html.escape(f.get("name") or "") for f in files) + "</p>")
    body += f"<p>{html.escape(post.get('author_name') or 'Oxford Alpha Fund')}</p>"
    return {"subject": f"Quant Bootcamp: {post.get('title') or kind}", "title": kind, "body": body}


class EmailRequest(BaseModel):
    again: bool = False      # start over for a post that's already been emailed


@router.post("/posts/{post_id}/email")
async def email_post(post_id: str, req: EmailRequest, user: User = Depends(require_editor)):
    """Email the post to the next few Bootcamp members who haven't had it.
    The page calls this until ``remaining`` is 0."""
    async with _email_locks.setdefault(post_id, asyncio.Lock()):
        ref, post = await _load(post_id)
        state = post.get("email") or {}
        if state.get("finished_at") and not req.again:
            raise HTTPException(409, f"Already emailed to {len(state.get('sent') or [])} members. Use Email again to resend.")
        members = await _members()
        if not state or req.again and state.get("finished_at"):
            state = {"started_at": _now(), "by": str(user.id), "by_name": await _name_of(user), "sent": [], "failed": []}
        done = set(state.get("sent") or []) | set(state.get("failed") or [])
        todo = [uid for uid in sorted(members) if uid not in done]
        for uid in todo[:EMAIL_BATCH]:
            m = members[uid]
            mail = _post_email(post, m["first"])
            ok = await mailer.send_email(to=m["to"], subject=mail["subject"], title=mail["title"], body_html=mail["body"],
                                         cta_label="Open the Bootcamp page", cta_url=f"{BASE_URL}/bootcamp")
            state.setdefault("sent" if ok else "failed", []).append(uid)
        remaining = max(0, len(todo) - EMAIL_BATCH)
        state["total"] = len(state.get("sent") or []) + len(state.get("failed") or []) + remaining
        if not remaining:
            state["finished_at"] = _now()
        await ref.update({"email": state})
        post["email"] = state
    return {"ok": True, "remaining": remaining, "post": _view(post_id, post, True)}


# ── Attendance ───────────────────────────────────────────────────────────────
# One ``bootcamp_attendance`` document per session (id: its date), holding a
# mark per member. Analysts mark it; each member sees their own marks and
# percentage, nobody else's. Present counts as a full session and late as
# LATE_CREDIT of one; excused sessions don't count either way; a session counts for someone only once
# they've been marked for it, so nobody's percentage drops for a session that
# hasn't been taken yet.

ATTENDANCE = "bootcamp_attendance"
PRESENT, LATE, ABSENT, EXCUSED = "present", "late", "absent", "excused"
MARKS = (PRESENT, LATE, ABSENT, EXCUSED)
CREDIT = {PRESENT: 1.0, LATE: 0.8, ABSENT: 0.0}     # how much of a session each mark counts for
_attendance_lock = asyncio.Lock()


def _session_ids() -> List[str]:
    return [s["date"] for s in bootcamp_schedule()]


async def _roster() -> Dict[str, Dict[str, Any]]:
    """Everyone who is or was in the Bootcamp: uid -> name and Oxford email,
    and whether they're in it now or converted to Analyst."""
    return {uid: {k: m[k] for k in ("name", "email", "current", "converted")} for uid, m in (await _people()).items()}


async def _registers() -> Dict[str, Dict[str, str]]:
    """session id -> {uid: mark}, for every session in the schedule."""
    ids = _session_ids()
    out: Dict[str, Dict[str, str]] = {sid: {} for sid in ids}
    refs = [db_module.db.collection(ATTENDANCE).document(sid) for sid in ids]
    async for snap in db_module.db.get_all(refs):          # one round trip for all six
        if snap.exists:
            out[snap.id] = dict((snap.to_dict() or {}).get("marks") or {})
    return out


def attendance_summary(marks: Dict[str, str]) -> Dict[str, Any]:
    """{session: mark} -> attended, counted and the percentage (None until a
    session counts)."""
    counted = [m for m in marks.values() if m in CREDIT]
    attended = round(sum(CREDIT[m] for m in counted), 1)
    return {"attended": attended, "counted": len(counted),
            "percent": round(100 * attended / len(counted)) if counted else None}


@router.get("/attendance")
async def attendance(user: User = Depends(require_reader)):
    """An Analyst gets the whole register; a member gets their own line."""
    sessions = bootcamp_schedule()
    registers, access = await asyncio.gather(_registers(), access_of(user))
    if access == ACCESS_EDITOR:
        roster = await _roster()
        # Anyone marked whose account is gone still shows, so marks don't vanish.
        for marks in registers.values():
            for uid in marks:
                roster.setdefault(uid, {"name": "(no longer in the Bootcamp)", "email": ""})
        members = []
        for uid, who in roster.items():
            marks = {sid: registers[sid][uid] for sid in registers if uid in registers[sid]}
            members.append({"uid": uid, "name": who["name"], "email": who["email"], "marks": marks, **attendance_summary(marks)})
        members.sort(key=lambda m: m["name"].lower())
        return {"can_edit": True, "sessions": sessions, "members": members, "marks": list(MARKS)}
    uid = str(user.id)
    marks = {sid: registers[sid][uid] for sid in registers if uid in registers[sid]}
    return {"can_edit": False, "sessions": sessions, "mine": {"marks": marks, **attendance_summary(marks)}}


class AttendanceIn(BaseModel):
    marks: Dict[str, Optional[str]]     # uid -> mark, or None to clear it


@router.put("/attendance/{session_id}")
async def mark_attendance(session_id: str, req: AttendanceIn, user: User = Depends(require_editor)):
    """Set (or clear) marks for one session; the other marks are kept."""
    if session_id not in _session_ids():
        raise HTTPException(404, "No such session")
    roster = await _roster()
    if any(uid not in roster for uid in req.marks):
        _bootcamp_cache.clear()           # someone who joined in the last few minutes
        roster = await _roster()
    async with _attendance_lock:
        ref = db_module.db.collection(ATTENDANCE).document(session_id)
        doc = await ref.get()
        marks = dict(((doc.to_dict() or {}).get("marks") or {}) if doc.exists else {})
        for uid, mark in req.marks.items():
            if mark is None:
                marks.pop(uid, None)
                continue
            if mark not in MARKS:
                raise HTTPException(400, "A mark is present, late, absent or excused")
            if uid not in roster and uid not in marks:
                raise HTTPException(400, "That person isn't in the Bootcamp")
            marks[uid] = mark
        await ref.set({"marks": marks, "updated_at": _now(), "updated_by": str(user.id),
                       "updated_by_name": await _name_of(user)})
    return {"ok": True, "session": session_id, "marks": marks}



# ── Group projects ───────────────────────────────────────────────────────────
# Bootcamp members start projects (a name and a description, both editable
# by whoever runs it). Each project has a join code its owner shares:
# entering it joins straight away. Anyone else can ask to join instead, and
# the owner accepts or declines. Everyone on the Bootcamp page sees every
# project and who's in it, with their Oxford emails, so groups can get in
# touch. A member is in one project at a time; joining one withdraws their
# requests to the others. When the owner leaves, the longest-standing member
# takes over; a project nobody is left in is removed. Analysts see them all
# and can remove one.
#
# Analysts can also organise the groups themselves: create groups (these stay
# even when empty, and an Analyst-made group is run by the Analysts unless
# they make someone its lead), assign anyone in the Bootcamp to a group
# (moving them out of any other), take people out, and do anything the person
# running a group can (rename it, see its code, accept requests).

PROJECTS = "bootcamp_projects"
PROJECT_NAME_MAX = 80
PROJECT_DESCRIPTION_MAX = 2000
PROJECTS_PER_MEMBER = 1
_CODE_ALPHABET = "".join(c for c in string.ascii_uppercase + string.digits if c not in "O0I1")
_projects_lock = asyncio.Lock()


async def require_member(user: User = Depends(current_user_cached)) -> User:
    """Bootcamp members: the people who run and join group projects."""
    if await access_of(user) != ACCESS_READER:
        raise HTTPException(403, "Group projects are for Bootcamp members")
    return user


async def _all_projects() -> Dict[str, Dict[str, Any]]:
    return {d.id: (d.to_dict() or {}) for d in await db_module.db.collection(PROJECTS).get()}


def _projects_of(projects: Dict[str, Dict[str, Any]], uid: str) -> List[str]:
    return [pid for pid, p in projects.items() if uid in (p.get("members") or [])]


def _new_code(projects: Dict[str, Dict[str, Any]]) -> str:
    taken = {p.get("code") for p in projects.values()}
    while True:
        code = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(6))
        if code not in taken:
            return code


def _checked_project(name: str, description: str) -> Dict[str, str]:
    name = " ".join((name or "").split())
    if not name:
        raise HTTPException(400, "Give the project a name")
    if len(name) > PROJECT_NAME_MAX:
        raise HTTPException(400, f"Keep the name under {PROJECT_NAME_MAX} characters")
    description = (description or "").strip()
    if len(description) > PROJECT_DESCRIPTION_MAX:
        raise HTTPException(400, f"Keep the description under {PROJECT_DESCRIPTION_MAX:,} characters")
    return {"name": name, "description": description}


def _room_for(projects: Dict[str, Dict[str, Any]], uid: str) -> None:
    if len(_projects_of(projects, uid)) >= PROJECTS_PER_MEMBER:
        raise HTTPException(400, "You're already in a project. Leave it first to join another.")


async def _load_project(project_id: str) -> tuple:
    ref = db_module.db.collection(PROJECTS).document(project_id)
    doc = await ref.get()
    if not doc.exists:
        raise HTTPException(404, "No such project")
    return ref, doc.to_dict() or {}


def _owner_only(project: Dict[str, Any], user: User) -> None:
    if project.get("owner") != str(user.id):
        raise HTTPException(403, "Only the person running the project can do that")


async def _manager_only(project: Dict[str, Any], user: User) -> None:
    """Whoever runs the group, or any Analyst."""
    if project.get("owner") != str(user.id) and await access_of(user) != ACCESS_EDITOR:
        raise HTTPException(403, "Only the person running the project, or an Analyst, can do that")


def _without(project: Dict[str, Any], uid: str) -> Optional[Dict[str, Any]]:
    """The change that takes ``uid`` out of a project, or None if the project
    should go: a member-made project nobody is left in. An Analyst-made group
    stays, empty. If they ran it, the longest-standing member takes over."""
    members = [u for u in project.get("members") or [] if u != uid]
    if not members and not project.get("managed"):
        return None
    joined = dict(project.get("joined") or {})
    joined.pop(uid, None)
    change: Dict[str, Any] = {"members": members, "joined": joined}
    if project.get("owner") == uid:
        change["owner"] = min(members, key=lambda u: (_iso(joined.get(u)) or "", members.index(u))) if members else None
    return change


async def _withdraw_requests(uid: str, keep: Optional[str] = None) -> None:
    """Someone who's joined a project no longer wants into the others."""
    for pid, p in (await _all_projects()).items():
        if pid != keep and uid in (p.get("requests") or {}):
            requests = dict(p["requests"])
            requests.pop(uid)
            await db_module.db.collection(PROJECTS).document(pid).update({"requests": requests})


def _add_member(project: Dict[str, Any], uid: str) -> Dict[str, Any]:
    members = list(project.get("members") or [])
    if uid not in members:
        members.append(uid)
    joined = dict(project.get("joined") or {})
    joined.setdefault(uid, _now())
    requests = dict(project.get("requests") or {})
    requests.pop(uid, None)
    return {"members": members, "joined": joined, "requests": requests}


@router.get("/projects")
async def list_projects(user: User = Depends(require_reader)):
    """Every project, with who's in it and their Oxford emails. The owner
    also gets the join code and the requests waiting on them."""
    uid = str(user.id)
    access, roster, projects = await asyncio.gather(access_of(user), _roster(), _all_projects())

    def who(u: str) -> Dict[str, Any]:
        # Name and email only: members see this, and who has converted is for Analysts (judging).
        m = roster.get(u) or {}
        return {"uid": u, "name": m.get("name", "(no longer in the Bootcamp)"), "email": m.get("email", "")}

    out = []
    for pid, p in projects.items():
        members = list(p.get("members") or [])
        is_owner = p.get("owner") == uid
        manages = is_owner or access == ACCESS_EDITOR
        view = {
            "id": pid, "name": p.get("name") or "", "description": p.get("description") or "",
            "owner": p.get("owner"), "owner_name": who(p.get("owner"))["name"] if p.get("owner") else "",
            "members": [{**who(u), "is_owner": u == p.get("owner")} for u in members],
            "is_member": uid in members, "is_owner": is_owner,
            "requested": uid in (p.get("requests") or {}),
            "created_at": _iso(p.get("created_at")),
            "managed": bool(p.get("managed")), "can_manage": manages,
        }
        if uid in members or access == ACCESS_EDITOR:
            view["submission"] = _submission_view(p, uid in members)
        view["presentation"] = (p.get("presentation") or {}).get("slot")
        if manages:
            view["code"] = p.get("code")
            view["requests"] = [{**who(u), "at": _iso(r.get("at"))} for u, r in (p.get("requests") or {}).items()]
        out.append(view)
    out.sort(key=lambda v: (not v["is_member"], v["created_at"] or ""))
    # Everyone starts here: the members not in a project yet, so people
    # looking for a group (or for teammates) can find each other.
    placed = {u for p in projects.values() for u in p.get("members") or []}
    undecided = sorted(({"uid": u, **who(u)} for u, m in roster.items()
                        if m["current"] and u not in placed), key=lambda m: m["name"].lower())
    editor = access == ACCESS_EDITOR
    extras, reviewers = await asyncio.gather(checkin_extras(projects, uid, editor, roster),
                                             _list_reviewers() if editor else asyncio.sleep(0, []))
    for view in out:
        if view["id"] in extras:
            view["week7"] = extras[view["id"]]
    return {"projects": out, "is_member": access == ACCESS_READER, "can_moderate": editor,
            "in_project": any(v["is_member"] for v in out), "undecided": undecided, "me": uid,
            "analysts": [{"id": a["id"], "name": a["name"]} for a in reviewers] if editor else [],
            "week7": {"first_day": CHECKIN_FIRST_DAY.isoformat(), "last_day": CHECKIN_LAST_DAY.isoformat(),
                      "minutes": CHECKIN_MINUTES},
            "presentations": _presentation_schedule(projects, editor)}


class ProjectIn(BaseModel):
    name: str
    description: str = ""


@router.post("/projects")
async def create_project(req: ProjectIn, user: User = Depends(require_member)):
    uid = str(user.id)
    fields = _checked_project(req.name, req.description)
    async with _projects_lock:
        projects = await _all_projects()
        _room_for(projects, uid)
        project = {**fields, "owner": uid, "members": [uid], "joined": {uid: _now()}, "requests": {},
                   "code": _new_code(projects), "created_at": _now()}
        ref = db_module.db.collection(PROJECTS).document()
        await ref.set(project)
    await _withdraw_requests(uid, keep=ref.id)
    return {"ok": True, "id": ref.id, "code": project["code"]}


@router.put("/projects/{project_id}")
async def update_project(project_id: str, req: ProjectIn, user: User = Depends(require_reader)):
    """Rename it or change the description: whoever runs it, or an Analyst."""
    ref, project = await _load_project(project_id)
    await _manager_only(project, user)
    await ref.update({**_checked_project(req.name, req.description), "updated_at": _now()})
    return {"ok": True}


@router.post("/projects/{project_id}/code")
async def new_code(project_id: str, user: User = Depends(require_reader)):
    """A fresh join code (the old one stops working), say if it got around."""
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        await _manager_only(project, user)
        code = _new_code(await _all_projects())
        await ref.update({"code": code})
    return {"ok": True, "code": code}


class JoinCode(BaseModel):
    code: str


@router.post("/projects/join")
async def join_with_code(req: JoinCode, user: User = Depends(require_member)):
    uid = str(user.id)
    code = "".join((req.code or "").split()).upper()
    async with _projects_lock:
        projects = await _all_projects()
        match = next((pid for pid, p in projects.items() if code and p.get("code") == code), None)
        if match is None:
            raise HTTPException(404, "No project has that code. Check it with the person running the project.")
        if uid in (projects[match].get("members") or []):
            return {"ok": True, "id": match}
        _room_for(projects, uid)
        await db_module.db.collection(PROJECTS).document(match).update(_add_member(projects[match], uid))
    await _withdraw_requests(uid, keep=match)
    return {"ok": True, "id": match, "name": projects[match].get("name")}


@router.post("/projects/{project_id}/request")
async def request_to_join(project_id: str, user: User = Depends(require_member)):
    uid = str(user.id)
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if uid in (project.get("members") or []):
            raise HTTPException(400, "You're already in this project")
        _room_for(await _all_projects(), uid)
        requests = dict(project.get("requests") or {})
        requests[uid] = {"at": _now()}
        await ref.update({"requests": requests})
    return {"ok": True}


@router.delete("/projects/{project_id}/request")
async def cancel_request(project_id: str, user: User = Depends(require_member)):
    ref, project = await _load_project(project_id)
    requests = dict(project.get("requests") or {})
    if requests.pop(str(user.id), None) is not None:
        await ref.update({"requests": requests})
    return {"ok": True}


class RequestDecision(BaseModel):
    accept: bool


@router.post("/projects/{project_id}/requests/{member_uid}")
async def decide_request(project_id: str, member_uid: str, req: RequestDecision, user: User = Depends(require_reader)):
    """Whoever runs the group (or an Analyst) lets someone in, or doesn't."""
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        await _manager_only(project, user)
        requests = dict(project.get("requests") or {})
        if member_uid not in requests:
            raise HTTPException(404, "That request isn't there any more")
        if not req.accept:
            requests.pop(member_uid)
            await ref.update({"requests": requests})
            return {"ok": True}
        projects = await _all_projects()
        if _projects_of(projects, member_uid):
            requests.pop(member_uid)
            await ref.update({"requests": requests})
            raise HTTPException(400, "They've joined another project since asking")
        await ref.update(_add_member(project, member_uid))
    await _withdraw_requests(member_uid, keep=project_id)
    return {"ok": True}


@router.post("/projects/{project_id}/leave")
async def leave_project(project_id: str, user: User = Depends(require_member)):
    uid = str(user.id)
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if uid not in (project.get("members") or []):
            raise HTTPException(400, "You're not in this project")
        change = _without(project, uid)
        if change is None:
            await ref.delete()             # nobody left
            await _discard_submission(project)
            return {"ok": True, "removed": True}
        await ref.update(change)
    return {"ok": True, "removed": False}


@router.delete("/projects/{project_id}")
async def remove_project(project_id: str, user: User = Depends(require_editor)):
    """Analysts can take a project down (say it was a test, or abandoned).
    Its check-in comes off the calendar and its notes go with it."""
    ref, project = await _load_project(project_id)
    await _drop_calendar_event(project.get("checkin") or {})
    await ref.delete()
    await db_module.db.collection(NOTES).document(project_id).delete()
    await _discard_submission(project)
    return {"ok": True}


# ── Analysts organising the groups ───────────────────────────────────────────

@router.post("/projects/groups")
async def create_group(req: ProjectIn, user: User = Depends(require_editor)):
    """An Analyst-made group: starts empty, stays even when empty, and is run
    by the Analysts until they make one of its members the lead."""
    fields = _checked_project(req.name, req.description)
    async with _projects_lock:
        project = {**fields, "owner": None, "members": [], "joined": {}, "requests": {}, "managed": True,
                   "code": _new_code(await _all_projects()), "created_at": _now(), "created_by": str(user.id)}
        ref = db_module.db.collection(PROJECTS).document()
        await ref.set(project)
    return {"ok": True, "id": ref.id}


class AssignIn(BaseModel):
    uid: str


@router.post("/projects/{project_id}/members")
async def assign_member(project_id: str, req: AssignIn, user: User = Depends(require_editor)):
    """Put someone in the Bootcamp into this group, taking them out of any
    other they're in (and withdrawing their requests elsewhere)."""
    uid = req.uid
    if uid not in await _roster():
        raise HTTPException(400, "That person isn't in the Bootcamp")
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if uid in (project.get("members") or []):
            return {"ok": True}
        for pid, other in (await _all_projects()).items():
            if pid != project_id and uid in (other.get("members") or []):
                change = _without(other, uid)
                other_ref = db_module.db.collection(PROJECTS).document(pid)
                await (other_ref.delete() if change is None else other_ref.update(change))
                if change is None:
                    await _discard_submission(other)
        await ref.update(_add_member(project, uid))
    await _withdraw_requests(uid, keep=project_id)
    return {"ok": True}


@router.delete("/projects/{project_id}/members/{member_uid}")
async def unassign_member(project_id: str, member_uid: str, user: User = Depends(require_editor)):
    """Take someone out of a group; they go back to not being in one."""
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if member_uid not in (project.get("members") or []):
            raise HTTPException(404, "They're not in this group")
        change = _without(project, member_uid)
        if change is None:
            await ref.delete()
            await _discard_submission(project)
            return {"ok": True, "removed": True}
        await ref.update(change)
    return {"ok": True, "removed": False}


@router.post("/projects/{project_id}/lead")
async def make_lead(project_id: str, req: AssignIn, user: User = Depends(require_editor)):
    """Make a member the group's lead: they run it (code, requests, name)."""
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if req.uid not in (project.get("members") or []):
            raise HTTPException(400, "Only someone in the group can lead it")
        await ref.update({"owner": req.uid})
    return {"ok": True}


# ── Week 7 group check-ins ───────────────────────────────────────────────────
# Each member of a group marks when they're free in week 7 on the same kind
# of grid as the interviews (London half hours, 7am to 7pm). The group sees
# how many of them are free in each slot; an Analyst picks one and books a
# 30-minute check-in with one Analyst. That makes a Google Meet on the
# Alpha Fund calendar with every member and the Analyst as guests, and one
# email to the whole group with the Analyst copied in, invite attached.
# Analysts keep notes on each group, shared between them and never shown to
# the members: they're stored apart from the group, so no member's view of
# it can ever carry them.

CHECKIN_FIRST_DAY = dt.date(2026, 11, 22)       # keep in step with GROUP_WINDOW in availability.js
CHECKIN_LAST_DAY = dt.date(2026, 11, 28)
CHECKIN_FIRST_HOUR, CHECKIN_LAST_HOUR = 7, 18   # London; the last slot starts 18:30
CHECKIN_MINUTES = 30
NOTES = "bootcamp_group_notes"
NOTE_MAX = 2000


def checkin_slot(raw: Any) -> dt.datetime:
    """One half-hour slot in the week-7 window, as UTC; ValueError otherwise."""
    when = raw if isinstance(raw, dt.datetime) else dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("a slot needs a timezone")
    local = when.astimezone(LONDON_TZ)
    if not CHECKIN_FIRST_DAY <= local.date() <= CHECKIN_LAST_DAY:
        raise ValueError("outside week 7")
    if not CHECKIN_FIRST_HOUR <= local.hour <= CHECKIN_LAST_HOUR or local.minute not in (0, 30) or local.second:
        raise ValueError("not a half-hour slot between 7am and 7pm")
    return when.astimezone(dt.timezone.utc).replace(microsecond=0)


def _slot_key(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:00Z")


def _availability_view(project: Dict[str, Any], roster: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    """How many of the group are free in each slot, and who: members only
    (someone who has left no longer counts)."""
    members = list(project.get("members") or [])
    marked = project.get("availability") or {}
    who: Dict[str, List[str]] = {}
    for uid in members:
        for key in marked.get(uid) or []:
            who.setdefault(key, []).append(roster.get(uid, {}).get("name", "?"))
    filled = [roster.get(u, {}).get("name", "?") for u in members if marked.get(u)]
    missing = [roster.get(u, {}).get("name", "?") for u in members if not marked.get(u)]
    return {"who": who, "filled": filled, "missing": missing, "size": len(members)}


def _checkin_view(checkin: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not checkin.get("when"):
        return None
    when = checkin["when"]
    return {"when": _slot_key(when) if isinstance(when, dt.datetime) else str(when),
            "label": _fmt_when(when) if isinstance(when, dt.datetime) else str(when),
            "analyst_id": checkin.get("analyst_id"), "analyst_name": checkin.get("analyst_name") or "",
            "meet_link": checkin.get("meet_link"), "message": checkin.get("message") or ""}


async def checkin_extras(projects: Dict[str, Dict[str, Any]], uid: str, editor: bool,
                         roster: Dict[str, Dict[str, str]]) -> Dict[str, Dict[str, Any]]:
    """Per group, what this viewer may see of week 7: the booked check-in
    and the group's availability for its members and for Analysts, the
    viewer's own marks, and the Analysts' notes for Analysts alone."""
    notes: Dict[str, List[Dict[str, Any]]] = {}
    sent: Dict[str, List[Dict[str, Any]]] = {}
    if editor and projects:
        refs = [db_module.db.collection(NOTES).document(pid) for pid in projects]
        async for snap in db_module.db.get_all(refs):
            if snap.exists:
                data = snap.to_dict() or {}
                notes[snap.id] = list(data.get("notes") or [])
                sent[snap.id] = list(data.get("messages") or [])
    out: Dict[str, Dict[str, Any]] = {}
    for pid, p in projects.items():
        is_member = uid in (p.get("members") or [])
        if not (is_member or editor):
            continue
        extra: Dict[str, Any] = {"booked": _checkin_view(p.get("checkin") or {}),
                                 "availability": _availability_view(p, roster)}
        if is_member:
            extra["mine"] = list((p.get("availability") or {}).get(uid) or [])
        if editor:
            extra["notes"] = [{**n, "at": _iso(n.get("at"))} for n in notes.get(pid, [])]
            extra["messages"] = [{**m, "at": _iso(m.get("at"))} for m in sent.get(pid, [])][-MESSAGES_SHOWN:]
        out[pid] = extra
    return out


_analysts_cache: Dict[int, tuple] = {}


async def _list_reviewers() -> List[Dict[str, str]]:
    """The Analysts (and admins) who can take a check-in, with an email to
    invite: two small queries, kept five minutes, not a scan of every account."""
    key, now = id(db_module.db), time.monotonic()
    hit = _analysts_cache.get(key)
    if hit and now - hit[0] < BOOTCAMP_SECONDS:
        return hit[1]
    users = db_module.db.collection("users")
    fields = ["full_name", "username", "email", "membership", "track", "is_admin"]
    found: Dict[str, Dict[str, Any]] = {}
    for q in (users.where(filter=FieldFilter("membership", "in", sorted(mb.ANALYST_MEMBERSHIPS))),
              users.where(filter=FieldFilter("is_admin", "==", True))):
        for d in await q.select(fields).get():
            found[d.id] = d.to_dict() or {}
    out = [{"id": uid, "name": (u.get("full_name") or "").strip() or u.get("username") or uid, "email": u["email"]}
           for uid, u in found.items()
           if u.get("email") and (u.get("is_admin") or mb.membership_of(u) in mb.ANALYST_MEMBERSHIPS)]
    out.sort(key=lambda a: a["name"].lower())
    _analysts_cache[key] = (now, out)
    return out


class AvailabilityIn(BaseModel):
    slots: List[str]


@router.put("/projects/{project_id}/availability")
async def set_availability(project_id: str, req: AvailabilityIn, user: User = Depends(require_member)):
    """A member's own free slots in week 7, for their own group."""
    uid = str(user.id)
    if len(req.slots) > 7 * 24 * 2:
        raise HTTPException(400, "Too many slots")
    try:
        keys = sorted({_slot_key(checkin_slot(s)) for s in req.slots})
    except ValueError as exc:
        raise HTTPException(400, f"That isn't a week-7 slot ({exc})")
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if uid not in (project.get("members") or []):
            raise HTTPException(403, "You can only mark your availability for your own group")
        availability = dict(project.get("availability") or {})
        availability[uid] = keys
        await ref.update({"availability": availability})
    return {"ok": True, "slots": keys}


class CheckinIn(BaseModel):
    when: str
    analyst_id: str
    message: str = ""


async def _drop_calendar_event(checkin: Dict[str, Any]) -> None:
    if checkin.get("gcal_event_id"):
        try:
            await gcal.delete_event(checkin["gcal_event_id"])
        except Exception:
            pass                            # best effort: the booking itself matters more


async def _group_addresses(project: Dict[str, Any]) -> List[Tuple[str, List[str]]]:
    """Each member's name and the addresses they hear from us at."""
    roster = await _people()
    return [(roster[u]["name"], [a.strip() for a in roster[u]["to"].split(",") if a.strip()])
            for u in project.get("members") or [] if u in roster and roster[u]["to"]]


def _checkin_ics(project: Dict[str, Any], checkin: Dict[str, Any], people: List[Tuple[str, List[str]]]) -> bytes:
    when = checkin["when"]
    end = when + dt.timedelta(minutes=CHECKIN_MINUTES)
    guests = [(name, addrs[0]) for name, addrs in people] + [(checkin["analyst_name"], checkin["analyst_email"])]
    first, more = guests[0], guests[1:]
    common = dict(summary=f"Bootcamp check-in: {project.get('name') or 'your group'}",
                  description=f"Week 7 group check-in with {checkin['analyst_name']}."
                              + (f"\nJoin with Google Meet: {checkin['meet_link']}" if checkin.get("meet_link") else ""),
                  start=when, end=end, attendee_name=first[0], attendee_email=first[1],
                  more_attendees=more, location=checkin.get("meet_link") or "Online, details to follow")
    if checkin.get("gcal_ical_uid") and checkin.get("gcal_organizer"):
        return mailer.build_ics_invite(uid=checkin["gcal_ical_uid"], uid_domain=None, organizer_name="Alpha Fund",
                                       organizer_email=checkin["gcal_organizer"],
                                       sequence=checkin.get("gcal_sequence") or 0, **common)
    return mailer.build_ics_invite(uid=f"checkin-{_slot_key(when)}-{uuid.uuid4().hex[:8]}", method="PUBLISH",
                                   organizer_name="Alpha Fund", organizer_email="admin@alphabook.uk", **common)


async def _email_group(project: Dict[str, Any], checkin: Dict[str, Any], *, subject: str, title: str,
                       intro: str, ics: Optional[bytes]) -> bool:
    """One email to the whole group with the Analyst copied: a shared thread,
    so a reply-all reaches everyone if anything needs to change."""
    people = await _group_addresses(project)
    to = ", ".join(a for _, addrs in people for a in addrs)
    analyst_email = checkin.get("analyst_email") or ""
    if not to and not analyst_email:
        return False
    names = ", ".join(html.escape(n) for n, _ in people) or "everyone"
    analyst = html.escape(checkin.get("analyst_name") or "an Analyst")
    note = (f'<p style="color:#555;">A note from {analyst}: &ldquo;{html.escape(checkin["message"])}&rdquo;</p>'
            if checkin.get("message") else "")
    body = (f"<p>Hi {names},</p><p>{intro}</p>{_meet_block(checkin)}"
            f"<p><strong>Group:</strong> {html.escape(project.get('name') or '')}<br>"
            f"<strong>With:</strong> {analyst}"
            + (f', <a href="mailto:{html.escape(analyst_email)}">{html.escape(analyst_email)}</a>' if analyst_email else "")
            + f"</p>{note}<p>If anything needs to change, reply all to this email.</p>")
    return await mailer.send_email(to=to or analyst_email, cc=analyst_email if to else None, subject=subject,
                                   title=title, body_html=body, ics=ics,
                                   cta_label="Open the Bootcamp page", cta_url=f"{BASE_URL}/bootcamp#projects")


@router.post("/projects/{project_id}/checkin")
async def book_checkin(project_id: str, req: CheckinIn, user: User = Depends(require_editor)):
    """Book (or move) a group's 30-minute week-7 check-in with one Analyst.
    Invites go to every member and the Analyst; booking again replaces the
    old time, and the old calendar event goes."""
    try:
        when = checkin_slot(req.when)
    except ValueError as exc:
        raise HTTPException(400, f"Pick a week-7 slot ({exc})")
    analyst = next((a for a in await _list_reviewers() if a["id"] == req.analyst_id), None)
    if analyst is None:
        raise HTTPException(400, "Choose an Analyst with an email on file")
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        if not project.get("members"):
            raise HTTPException(400, "There's nobody in this group to meet yet")
        previous = project.get("checkin") or {}
        await _drop_calendar_event(previous)
        people = await _group_addresses(project)
        created = await gcal.create_meet_event(
            summary=f"Bootcamp check-in: {project.get('name') or 'group'}",
            description=f"Week 7 group check-in with {analyst['name']}.",
            start=when, end=when + dt.timedelta(minutes=CHECKIN_MINUTES),
            attendee_emails=[a for _, addrs in people for a in addrs] + [analyst["email"]],
        ) or {}
        checkin = {"when": when, "analyst_id": analyst["id"], "analyst_name": analyst["name"],
                   "analyst_email": analyst["email"], "message": (req.message or "").strip()[:1000],
                   "meet_link": created.get("meet_link"), "gcal_event_id": created.get("event_id"),
                   "gcal_ical_uid": created.get("ical_uid"), "gcal_organizer": created.get("organizer_email"),
                   "gcal_sequence": created.get("sequence"),
                   "booked_by": str(user.id), "booked_at": _now()}
        await ref.update({"checkin": checkin})
    moved = previous.get("when") and previous.get("when") != when
    sent = await _email_group(
        project, checkin, ics=_checkin_ics(project, checkin, people),
        subject=f"Bootcamp check-in {'moved to' if moved else 'booked for'} {_fmt_when(when)}",
        title="Check-in moved" if moved else "Check-in booked",
        intro=(f"Your group's 30-minute week-7 check-in is "
               f"{'now' if moved else ''} on <strong>{_fmt_when(when)}</strong>. There's nothing to confirm."
               + (f" This replaces {_fmt_when(previous['when'])}." if moved else "")))
    return {"ok": True, "checkin": _checkin_view(checkin), "emailed": sent}


@router.delete("/projects/{project_id}/checkin")
async def cancel_checkin(project_id: str, user: User = Depends(require_editor)):
    """Call a check-in off: the calendar event goes and the group is told."""
    async with _projects_lock:
        ref, project = await _load_project(project_id)
        checkin = project.get("checkin") or {}
        if not checkin.get("when"):
            raise HTTPException(404, "This group has no check-in booked")
        await _drop_calendar_event(checkin)
        await ref.update({"checkin": {}})
    await _email_group(project, checkin, ics=None, subject=f"Bootcamp check-in on {_fmt_when(checkin['when'])} cancelled",
                       title="Check-in cancelled",
                       intro=f"Your group's check-in on <strong>{_fmt_when(checkin['when'])}</strong> has been "
                             f"cancelled. An Analyst will be in touch about a new time.")
    return {"ok": True}


class NoteIn(BaseModel):
    text: str


@router.post("/projects/{project_id}/notes")
async def add_note(project_id: str, req: NoteIn, user: User = Depends(require_editor)):
    """A note on a group, for the Analysts only."""
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(400, "Write the note")
    if len(text) > NOTE_MAX:
        raise HTTPException(400, f"Keep notes under {NOTE_MAX:,} characters")
    await _load_project(project_id)
    ref = db_module.db.collection(NOTES).document(project_id)
    async with _projects_lock:
        doc = await ref.get()
        notes = list(((doc.to_dict() or {}).get("notes") or []) if doc.exists else [])
        note = {"id": uuid.uuid4().hex[:10], "text": text, "by": str(user.id), "by_name": await _name_of(user),
                "at": _now()}
        notes.append(note)
        await ref.set({"notes": notes}, merge=True)
    return {"ok": True, "note": {**note, "at": _iso(note["at"])}}


@router.delete("/projects/{project_id}/notes/{note_id}")
async def delete_note(project_id: str, note_id: str, user: User = Depends(require_editor)):
    """Take back a note you wrote."""
    ref = db_module.db.collection(NOTES).document(project_id)
    async with _projects_lock:
        doc = await ref.get()
        notes = list(((doc.to_dict() or {}).get("notes") or []) if doc.exists else [])
        mine = next((n for n in notes if n.get("id") == note_id), None)
        if mine is None:
            raise HTTPException(404, "No such note")
        if mine.get("by") != str(user.id) and not user.is_admin:
            raise HTTPException(403, "Only the Analyst who wrote a note can delete it")
        await ref.set({"notes": [n for n in notes if n.get("id") != note_id]}, merge=True)
    return {"ok": True}


# ── Emailing a group ─────────────────────────────────────────────────────────
# Any Analyst can write to a group: one email with the chosen members all on
# it and the Analyst who wrote it copied, so it's one thread anyone can
# reply-all on (to sort out a room, say). Only that Analyst is copied; the
# others see a line saying it was sent, in the same Analyst-only document as
# the notes.
MESSAGE_SUBJECT_MAX = 150
MESSAGE_BODY_MAX = 5000
MESSAGES_SHOWN = 10


class GroupMessageIn(BaseModel):
    subject: str = ""
    body: str
    members: Optional[List[str]] = None      # who gets it; everyone in the group if left out


def _message_body(body: str) -> str:
    blocks = [b.strip() for b in re.split(r"\n\s*\n", html.escape(body)) if b.strip()]
    return "".join(f"<p>{_linked(b).replace(chr(10), '<br>')}</p>" for b in blocks)


@router.post("/projects/{project_id}/message")
async def message_group(project_id: str, req: GroupMessageIn, user: User = Depends(require_editor)):
    """One email to the members chosen, the sending Analyst on Cc."""
    body = (req.body or "").strip()
    if not body:
        raise HTTPException(400, "Write the message")
    if len(body) > MESSAGE_BODY_MAX:
        raise HTTPException(400, f"Keep the message under {MESSAGE_BODY_MAX:,} characters")
    _, project = await _load_project(project_id)
    members = list(project.get("members") or [])
    chosen = members if req.members is None else [u for u in members if u in set(req.members)]
    if not chosen:
        raise HTTPException(400, "Choose at least one member of the group")
    roster = await _people()
    people = [(roster[u]["name"], [a.strip() for a in roster[u]["to"].split(",") if a.strip()])
              for u in chosen if u in roster and roster[u]["to"]]
    if not people:
        raise HTTPException(400, "None of them has an email on file")
    me = next((a for a in await _list_reviewers() if a["id"] == str(user.id)), None)
    cc = (me or {}).get("email") or (user.email or "")
    name = await _name_of(user)
    group = project.get("name") or "your group"
    subject = " ".join((req.subject or "").split())[:MESSAGE_SUBJECT_MAX] or f"Bootcamp group: {group}"
    to = ", ".join(a for _, addrs in people for a in addrs)
    html_body = (f"<p>Hi {', '.join(html.escape(n.split()[0]) for n, _ in people)},</p>{_message_body(body)}"
                 f"<p>{html.escape(name)}</p>"
                 f'<p style="color:#555;font-size:13px;">Reply all so everyone in {html.escape(group)} sees your answer.</p>')
    ok = await mailer.send_email(to=to, cc=cc or None, subject=subject, title="Quant Bootcamp", body_html=html_body)
    if not ok:
        raise HTTPException(502, "The email couldn't be sent. Try again in a minute.")
    record = {"id": uuid.uuid4().hex[:10], "subject": subject, "by": str(user.id), "by_name": name,
              "to": [n for n, _ in people], "at": _now()}
    ref = db_module.db.collection(NOTES).document(project_id)
    async with _projects_lock:
        doc = await ref.get()
        sent = list(((doc.to_dict() or {}).get("messages") or []) if doc.exists else [])
        await ref.set({"messages": (sent + [record])[-50:]}, merge=True)
    return {"ok": True, "sent_to": record["to"], "cc": cc}


# ── Group submissions ────────────────────────────────────────────────────────
# Each group hands in its work here: files plus a short note, kept on the
# group's own document. Anyone in the group can add files, take any of them
# off and change the note; Analysts can open everything but change nothing;
# nobody else sees it at all. Files live in storage under the group, and go
# when the group does.
SUBMISSION_FILES = 30
SUBMISSION_NOTE_MAX = 3000
SUBMISSION_CLAIM = "sub:"          # marks a view link as one for a submission file


def _submission_view(project: Dict[str, Any], editable: bool) -> Dict[str, Any]:
    sub = project.get("submission") or {}
    return {"files": [{"id": f["id"], "name": f.get("name") or "", "size": f.get("size") or 0,
                       "view": viewer_of(f.get("name") or "", f.get("size") or 0),
                       "by_name": f.get("uploaded_by_name") or "", "at": _iso(f.get("uploaded_at"))}
                      for f in sub.get("files") or []],
            "note": sub.get("note") or "", "updated_at": _iso(sub.get("updated_at")),
            "updated_by_name": sub.get("updated_by_name") or "", "can_edit": editable}


def _submission_entry(project: Dict[str, Any], file_id: str) -> Dict[str, Any]:
    entry = next((f for f in (project.get("submission") or {}).get("files") or [] if f.get("id") == file_id), None)
    if entry is None:
        raise HTTPException(404, "No such file")
    return entry


async def _discard_submission(project: Dict[str, Any]) -> None:
    paths = [f["blob"] for f in (project.get("submission") or {}).get("files") or [] if f.get("blob")]
    if paths and db_module.bucket:
        await asyncio.to_thread(_delete_blobs, paths)


async def _in_group(project_id: str, user: User) -> tuple:
    """The group, if this person is in it: the only people who change its submission."""
    ref, project = await _load_project(project_id)
    if str(user.id) not in (project.get("members") or []):
        raise HTTPException(403, "Only the group's members can change its submission")
    return ref, project


async def _can_see(project_id: str, user: User) -> Dict[str, Any]:
    """The group, if this person may see its submission: its members and Analysts."""
    _, project = await _load_project(project_id)
    if str(user.id) not in (project.get("members") or []) and await access_of(user) != ACCESS_EDITOR:
        raise HTTPException(403, "Only the group and the Analysts can see this submission")
    return project


def _touched(sub: Dict[str, Any], name: str) -> Dict[str, Any]:
    return {**sub, "updated_at": _now(), "updated_by_name": name}


@router.post("/projects/{project_id}/submission/files")
async def add_submission_file(project_id: str, file: UploadFile = File(...), user: User = Depends(require_reader)):
    """Add one file to the group's submission."""
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")
    _, project = await _in_group(project_id, user)
    if len((project.get("submission") or {}).get("files") or []) >= SUBMISSION_FILES:
        raise HTTPException(400, f"A submission can have up to {SUBMISSION_FILES} files. Take one off first.")
    name = _safe_name(file.filename or "")
    if _extension(name) not in ALLOWED_EXTENSIONS:
        raise HTTPException(400, "That kind of file can't be uploaded. Slides, documents, spreadsheets, notebooks, "
                                 "code, images and zips are fine.")
    content = await file.read(FILE_MAX_BYTES + 1)
    if len(content) > FILE_MAX_BYTES:
        raise HTTPException(400, f"Files can be up to {FILE_MAX_BYTES // (1024 * 1024)} MB")
    if not content:
        raise HTTPException(400, "That file is empty")
    file_id = uuid.uuid4().hex[:12]
    blob_path = f"bootcamp/projects/{project_id}/{file_id}/{name}"
    content_type = file.content_type or "application/octet-stream"
    await asyncio.to_thread(db_module.bucket.blob(blob_path).upload_from_string, content, content_type=content_type)
    who = await _name_of(user)
    entry = {"id": file_id, "name": name, "size": len(content), "content_type": content_type, "blob": blob_path,
             "uploaded_at": _now(), "uploaded_by": str(user.id), "uploaded_by_name": who}
    async with _projects_lock:              # read again: someone else may have added one meanwhile
        try:
            ref, project = await _in_group(project_id, user)
        except HTTPException:
            await asyncio.to_thread(_delete_blobs, [blob_path])
            raise
        sub = dict(project.get("submission") or {})
        sub["files"] = list(sub.get("files") or []) + [entry]
        await ref.update({"submission": _touched(sub, who)})
        project["submission"] = _touched(sub, who)
    return {"ok": True, "submission": _submission_view(project, True)}


@router.delete("/projects/{project_id}/submission/files/{file_id}")
async def remove_submission_file(project_id: str, file_id: str, user: User = Depends(require_reader)):
    """Take a file off the submission, whoever in the group put it there."""
    async with _projects_lock:
        ref, project = await _in_group(project_id, user)
        sub = dict(project.get("submission") or {})
        gone = _submission_entry(project, file_id)
        sub["files"] = [f for f in sub.get("files") or [] if f.get("id") != file_id]
        sub = _touched(sub, await _name_of(user))
        await ref.update({"submission": sub})
        project["submission"] = sub
    if db_module.bucket and gone.get("blob"):
        await asyncio.to_thread(_delete_blobs, [gone["blob"]])
    return {"ok": True, "submission": _submission_view(project, True)}


class SubmissionNoteIn(BaseModel):
    note: str = ""


@router.put("/projects/{project_id}/submission/note")
async def set_submission_note(project_id: str, req: SubmissionNoteIn, user: User = Depends(require_reader)):
    """The note that goes with the files: what's in them, where to start."""
    note = (req.note or "").strip()
    if len(note) > SUBMISSION_NOTE_MAX:
        raise HTTPException(400, f"Keep the note under {SUBMISSION_NOTE_MAX:,} characters")
    async with _projects_lock:
        ref, project = await _in_group(project_id, user)
        sub = _touched({**(project.get("submission") or {}), "note": note}, await _name_of(user))
        await ref.update({"submission": sub})
        project["submission"] = sub
    return {"ok": True, "submission": _submission_view(project, True)}


@router.get("/projects/{project_id}/submission/files/{file_id}", include_in_schema=False)
async def download_submission_file(project_id: str, file_id: str, inline: bool = False,
                                   user: User = Depends(require_reader)):
    """Download a submission file (or show it, with ?inline=1): the group and Analysts only."""
    if not db_module.bucket:
        raise HTTPException(500, "Storage not configured")
    entry = _submission_entry(await _can_see(project_id, user), file_id)
    url = _signed_url(entry, inline)
    if url:
        return _no_store(RedirectResponse(url, status_code=303))
    data = await asyncio.to_thread(db_module.bucket.blob(entry["blob"]).download_as_bytes)
    return _file_response(entry, data, inline)


@router.get("/projects/{project_id}/submission/files/{file_id}/view", include_in_schema=False)
async def view_submission_file(project_id: str, file_id: str, user: User = Depends(require_reader)):
    """Open a submission file to read, as with lecture materials."""
    entry = _submission_entry(await _can_see(project_id, user), file_id)
    how = viewer_of(entry.get("name") or "", entry.get("size") or 0)
    base = f"/bootcamp/projects/{quote(project_id)}/submission/files/{quote(file_id)}"
    if how == "browser":
        url = _signed_url(entry, inline=True) if db_module.bucket else None
        return _no_store(RedirectResponse(url or f"{base}?inline=1", status_code=303))
    if how == "office":
        token = _view_token(SUBMISSION_CLAIM + project_id, file_id)
        src = f"{BASE_URL}/bootcamp/shared/{token}/{quote(entry.get('name') or 'file')}"
        return RedirectResponse(OFFICE_VIEWER + quote(src, safe=""), status_code=303)
    raise HTTPException(400, "That file can't be opened in the browser: download it instead")


# ── Mini-project presentation slots ─────────────────────────────────────────
# Twenty-minute slots on two evenings. Each group books one, and any member of
# the group can book, move or cancel it; Analysts can do it for any group.
# Everyone in the Bootcamp sees which slots are taken, by which group. The
# booking lives on the group's document; the one-instance lock keeps two
# groups from taking the same slot at once.
PRESENTATION_DAYS = ((dt.date(2026, 12, 2), "Exeter College"), (dt.date(2026, 12, 3), "Harris Manchester College"))
PRESENTATION_START = dt.time(17, 0)
PRESENTATION_END = dt.time(20, 0)
PRESENTATION_MINUTES = 20


def presentation_slots() -> List[Dict[str, str]]:
    """Every slot, in order: key (London time, "2026-12-02T17:00"), day, venue, times."""
    out = []
    for day, venue in PRESENTATION_DAYS:
        t = dt.datetime.combine(day, PRESENTATION_START)
        end = dt.datetime.combine(day, PRESENTATION_END)
        while t + dt.timedelta(minutes=PRESENTATION_MINUTES) <= end:
            stop = t + dt.timedelta(minutes=PRESENTATION_MINUTES)
            out.append({"key": t.strftime("%Y-%m-%dT%H:%M"), "day": day.isoformat(),
                        "day_label": f"{day.strftime('%A')} {day.day} {day.strftime('%B')}", "venue": venue,
                        "time": f"{t.strftime('%H:%M')}–{stop.strftime('%H:%M')}"})
            t = stop
    return out


_SLOT_KEYS = {s["key"] for s in presentation_slots()}


def _presentation_schedule(projects: Dict[str, Dict[str, Any]], editor: bool) -> Dict[str, Any]:
    taken = {}
    for pid, p in projects.items():
        slot = (p.get("presentation") or {}).get("slot")
        if slot:
            taken[slot] = {"group_id": pid, "group_name": p.get("name") or "",
                           "by_name": (p.get("presentation") or {}).get("by_name") or ""}
    slots = [{**s, **({"taken": taken[s["key"]]} if s["key"] in taken else {})} for s in presentation_slots()]
    booked = sum(1 for p in projects.values() if (p.get("presentation") or {}).get("slot"))
    groups = [p for p in projects.values() if p.get("members")]
    out: Dict[str, Any] = {"slots": slots, "minutes": PRESENTATION_MINUTES, "booked": booked, "groups": len(groups)}
    if editor:
        out["unbooked"] = sorted(p.get("name") or "" for p in groups if not (p.get("presentation") or {}).get("slot"))
    return out


async def _group_or_analyst(project_id: str, user: User) -> tuple:
    ref, project = await _load_project(project_id)
    if str(user.id) not in (project.get("members") or []) and await access_of(user) != ACCESS_EDITOR:
        raise HTTPException(403, "Only the group's members or an Analyst can book its slot")
    return ref, project


class PresentationIn(BaseModel):
    slot: str


@router.put("/projects/{project_id}/presentation")
async def book_presentation(project_id: str, req: PresentationIn, user: User = Depends(require_reader)):
    """Book (or move) the group's presentation slot."""
    if req.slot not in _SLOT_KEYS:
        raise HTTPException(400, "That isn't one of the presentation slots")
    async with _projects_lock:
        ref, project = await _group_or_analyst(project_id, user)
        for pid, other in (await _all_projects()).items():
            if pid != project_id and (other.get("presentation") or {}).get("slot") == req.slot:
                raise HTTPException(409, f"{other.get('name') or 'Another group'} has just taken that slot. Pick another.")
        booking = {"slot": req.slot, "by": str(user.id), "by_name": await _name_of(user), "at": _now()}
        await ref.update({"presentation": booking})
    slot = next(s for s in presentation_slots() if s["key"] == req.slot)
    return {"ok": True, "slot": slot}


@router.delete("/projects/{project_id}/presentation")
async def cancel_presentation(project_id: str, user: User = Depends(require_reader)):
    """Free the group's slot."""
    async with _projects_lock:
        ref, project = await _group_or_analyst(project_id, user)
        if not (project.get("presentation") or {}).get("slot"):
            raise HTTPException(400, "This group hasn't booked a slot")
        await ref.update({"presentation": None})
    return {"ok": True}


# ── Judging the mini-project pitches ─────────────────────────────────────────
# Analysts only; members never see any of it. Each Analyst scores a group
# once on the team criteria (A–D) and gives each member an individual bonus
# (E). Per Analyst:
#
#     team score       = A + B × (1 + D) + C + P     (P: presentation delivery)
#     individual score = team score + E               (max 15)
#
# Instead, an Analyst may give a member an overall score out of OVERALL_MAX
# (15), from the scoring form or straight from the ranking: it replaces the
# rubric for that member, from that Analyst. A sheet
# can be all overall scores with A–D left blank.
#
# A person's score is the average of the scores every Analyst gave them. One
# document per (group, Analyst), so Analysts never overwrite each other. The
# accept / reject flag is a note for now: nothing happens to anyone's account
# when it's set.

SCORES = "bootcamp_scores"
WITHDRAWN = "bootcamp_scores_withdrawn"     # withdrawn sheets are kept here, not deleted
DECISIONS = "bootcamp_decisions"
DECISION_HISTORY = 30                      # changes kept on each person's flag
# Saving a sheet can mean reading it, changing one score and writing it back
# (a score typed in the ranking). The app runs on one instance, so this lock
# keeps two quick saves from writing over each other.
_scores_lock = asyncio.Lock()
DECISION_VALUES = ("accept", "reject")
COMMENT_MAX = 2000

# criterion -> (allowed values, label, what it asks)
RUBRIC = {
    "a": ((1, 1.5, 2, 2.5, 3), "Quality of results",
          "Does it work as intended? Are the results meaningful, convincing and supported by evidence? "
          "Has the team tested and validated the approach?"),
    "b": ((1, 1.5, 2, 2.5, 3), "Technical sophistication",
          "How technically challenging is it? Does it show real technical skill beyond AI-generated code?"),
    "c": ((0, 0.5, 1, 1.5, 2), "Originality",
          "How creative or original is the idea? Is the approach to the problem interesting?"),
    "d": ((0.25, 0.5, 1), "Depth of understanding",
          "Mostly from the Q&A: do they understand their method, implementation and results, and can they "
          "explain decisions and limitations without leaning on AI-generated explanations?"),
    "p": ((0, 0.5, 1, 1.5, 2), "Presentation delivery",
          "Was the presentation smooth and well structured?"),
}
BONUS_VALUES = (0, 0.5, 1, 1.5, 2)
OVERALL_MAX = 15
BONUS_HELP = ("For exceptional contribution, initiative or technical understanding, shown by ownership "
              "and being able to discuss their work in depth.")


def team_score(s: Dict[str, Any]) -> float:
    return float(s["a"]) + float(s["b"]) * (1 + float(s["d"])) + float(s["c"]) + float(s["p"])


def has_rubric(s: Dict[str, Any]) -> bool:
    return all(s.get(k) is not None for k in RUBRIC)


def sheet_score(s: Dict[str, Any], uid: str) -> Optional[float]:
    """What one Analyst's sheet gives one member: their overall score if the
    Analyst gave one, else the rubric's team score plus their bonus, else
    nothing (a sheet of overall scores that left this member out)."""
    overall = (s.get("overall") or {}).get(uid)
    if overall is not None:
        return float(overall)
    if has_rubric(s):
        return team_score(s) + float((s.get("individual") or {}).get(uid, 0))
    return None


def max_individual() -> float:
    top = {k: max(v[0]) for k, v in RUBRIC.items()}
    return team_score(top) + max(BONUS_VALUES)


def _score_id(project_id: str, analyst_id: str) -> str:
    return f"{project_id}__{analyst_id}"


async def _all_scores() -> List[Dict[str, Any]]:
    return [d.to_dict() or {} for d in await db_module.db.collection(SCORES).get()]


async def _decisions() -> Dict[str, Dict[str, Any]]:
    return {d.id: (d.to_dict() or {}) for d in await db_module.db.collection(DECISIONS).get()}


# The final ranking score, out of 100: 85% the pitch score (out of OVERALL_MAX),
# 10% attendance, and 5% given in full only to the people in EXTRA_CREDIT.
FINAL_WEIGHTS = {"pitch": 0.85, "attendance": 0.10, "extra": 0.05}
EXTRA_CREDIT = {
    "tB95jV4gTBefIDC3Zod2SRYVkmX2": "Ivan Bakhturin",
    "T9qcd6AKruXdqMNpwIpoBgUwJiL2": "Fraser de Rivaz",
}


def final_score(pitch: Optional[float], attendance: Optional[int], uid: str) -> Optional[float]:
    """Out of 100. None until they have a pitch score; no attendance marked counts as 0."""
    if pitch is None:
        return None
    w = FINAL_WEIGHTS
    return round(100 * (w["pitch"] * pitch / OVERALL_MAX + w["attendance"] * (attendance or 0) / 100
                        + w["extra"] * (uid in EXTRA_CREDIT)), 1)


def attendance_percents(registers: Dict[str, Dict[str, str]]) -> Dict[str, Optional[int]]:
    """uid -> attendance percentage (None until a session counts), from the registers."""
    per: Dict[str, Dict[str, str]] = {}
    for sid, marks in registers.items():
        for uid, mark in marks.items():
            per.setdefault(uid, {})[sid] = mark
    return {uid: attendance_summary(marks)["percent"] for uid, marks in per.items()}


def judging_table(projects: Dict[str, Dict[str, Any]], scores: List[Dict[str, Any]],
                  roster: Dict[str, Dict[str, str]], decisions: Dict[str, Dict[str, Any]],
                  attendance: Optional[Dict[str, Optional[int]]] = None) -> Dict[str, Any]:
    """The averages per group and the ranking of everyone in the Bootcamp,
    including those since converted to Analyst."""
    attendance = attendance or {}
    by_project: Dict[str, List[Dict[str, Any]]] = {}
    for s in scores:
        if s.get("project_id") in projects:
            by_project.setdefault(s["project_id"], []).append(s)
    mean = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
    groups: Dict[str, Dict[str, Any]] = {}
    for pid, p in projects.items():
        groups[pid] = {"team": mean([team_score(s) for s in by_project.get(pid, []) if has_rubric(s)])}
    group_of = {u: pid for pid, p in projects.items() for u in p.get("members") or []}
    rows = []
    for uid, person in roster.items():
        if not (person.get("current", True) or person.get("converted")):
            continue                       # left the Bootcamp without converting
        pid = group_of.get(uid)
        sheets = by_project.get(pid, []) if pid else []
        marks = [m for m in (sheet_score(s, uid) for s in sheets) if m is not None]
        bonuses = [float((s.get("individual") or {}).get(uid, 0)) for s in sheets
                   if has_rubric(s) and (s.get("overall") or {}).get(uid) is None]
        d = decisions.get(uid) or {}
        rows.append({"uid": uid, "name": person["name"], "email": person.get("email", ""),
                     "project_id": pid, "project": (projects.get(pid) or {}).get("name", "") if pid else "",
                     "team": groups[pid]["team"] if pid else None,
                     "bonus": mean(bonuses),
                     "score": mean(marks),
                     "attendance": attendance.get(uid),
                     "extra": uid in EXTRA_CREDIT,
                     "converted": bool(person.get("converted")),
                     "final": final_score(mean(marks), attendance.get(uid), uid),
                     "decision": d.get("decision"),
                     "decided_by": (d.get("by_name") or "") if d.get("decision") else "",
                     "decided_at": _iso(d.get("at")) if d.get("decision") else None})
    rows.sort(key=lambda r: (r["final"] is None, -(r["final"] or 0), r["name"].lower()))
    rank, last = 0, None
    for i, r in enumerate(rows):
        if r["final"] is not None and r["final"] != last:
            rank, last = i + 1, r["final"]
        r["rank"] = rank if r["final"] is not None else None
    return {"groups": groups, "ranking": rows}


@router.get("/judging")
async def judging(user: User = Depends(require_judging_reader)):
    """Everything an Analyst needs to judge: the rubric, the groups in
    presentation order with your own scores, and the ranking."""
    uid = str(user.id)
    all_projects, roster, scores, decisions, registers = await asyncio.gather(
        _all_projects(), _roster(), _all_scores(), _decisions(), _registers())   # all at once, not in turn
    projects = {pid: p for pid, p in all_projects.items() if p.get("members")}
    attendance = attendance_percents(registers)
    table = judging_table(projects, scores, roster, decisions, attendance)
    mine = {s["project_id"]: s for s in scores if s.get("analyst_id") == uid}
    # Other Analysts' notes on each group, oldest first, without names (who judged stays hidden).
    notes: Dict[str, List[str]] = {}
    for s in sorted(scores, key=lambda s: _iso(s.get("updated_at")) or ""):
        if s.get("analyst_id") != uid and (s.get("comment") or "").strip():
            notes.setdefault(s.get("project_id"), []).append(s["comment"].strip())
    order = {s["key"]: i for i, s in enumerate(presentation_slots())}
    labels = {s["key"]: f"{s['day_label']}, {s['time']}" for s in presentation_slots()}
    groups = []
    for pid, p in projects.items():
        slot = (p.get("presentation") or {}).get("slot")
        own = mine.get(pid)
        groups.append({
            "id": pid, "name": p.get("name") or "", "slot": slot, "slot_label": labels.get(slot, ""),
            "members": [{"uid": u, "name": roster.get(u, {}).get("name", "(no longer in the Bootcamp)"),
                         "attendance": attendance.get(u), "converted": bool(roster.get(u, {}).get("converted"))}
                        for u in p.get("members") or []],
            "mine": {k: own.get(k) for k in (*RUBRIC, "individual", "overall", "comment")} if own else None,
            "notes": notes.get(pid, []),
            **table["groups"][pid],
        })
    groups.sort(key=lambda g: (order.get(g["slot"], 999), g["name"].lower()))
    ranking = table["ranking"]
    for r in ranking:                      # the overall score you gave each person, to edit in the ranking
        r["my_overall"] = ((mine.get(r["project_id"]) or {}).get("overall") or {}).get(r["uid"]) if r["project_id"] else None
    return {"rubric": [{"key": k, "label": v[1], "help": v[2], "values": list(v[0])} for k, v in RUBRIC.items()],
            "bonus": {"values": list(BONUS_VALUES), "help": BONUS_HELP},
            "formula": "Team = A + B × (1 + D) + C + P · Individual = Team + E",
            "max_team": team_score({k: max(v[0]) for k, v in RUBRIC.items()}), "max_individual": max_individual(),
            "max_overall": OVERALL_MAX,
            "weights": FINAL_WEIGHTS,
            "groups": groups, "ranking": ranking, "me": uid, "locked": not JUDGING_OPEN,
            "counts": {d: sum(1 for r in ranking if r["decision"] == d and not r["converted"])
                       for d in DECISION_VALUES}}


class ScoreIn(BaseModel):
    a: Optional[float] = None
    b: Optional[float] = None
    c: Optional[float] = None
    d: Optional[float] = None
    p: Optional[float] = None
    individual: Dict[str, float] = Field(default_factory=dict)
    overall: Dict[str, Optional[float]] = Field(default_factory=dict)
    comment: str = ""


@router.put("/projects/{project_id}/score")
async def score_project(project_id: str, req: ScoreIn, user: User = Depends(require_judge)):
    """Save (or change) your scores for a group and its members."""
    _, project = await _load_project(project_id)
    members = list(project.get("members") or [])
    if not members:
        raise HTTPException(400, "This group has nobody in it to score")
    sheet: Dict[str, Any] = {}
    given = [k for k in RUBRIC if getattr(req, k) is not None]
    if given and len(given) < len(RUBRIC):
        raise HTTPException(400, "Pick all of A, B, C, D and P, or leave them all blank and give overall scores")
    for key, (allowed, label, _) in RUBRIC.items():
        value = getattr(req, key)
        if value is not None and value not in allowed:
            raise HTTPException(400, f"{label}: pick one of {', '.join(f'{v:g}' for v in allowed)}")
        sheet[key] = value
    individual: Dict[str, float] = {}
    overall: Dict[str, float] = {}
    top = OVERALL_MAX
    for uid in members:
        bonus = req.individual.get(uid, 0)
        if bonus not in BONUS_VALUES:
            raise HTTPException(400, f"Individual bonus: pick one of {', '.join(f'{v:g}' for v in BONUS_VALUES)}")
        individual[uid] = bonus
        whole = req.overall.get(uid)
        if whole is not None:
            if not 0 <= whole <= top:
                raise HTTPException(400, f"An overall score is out of {top:g}: give one between 0 and {top:g}")
            overall[uid] = round(float(whole), 2)
    if not has_rubric(sheet) and not overall:
        raise HTTPException(400, "Pick A, B, C, D and P, or give at least one overall score")
    comment = (req.comment or "").strip()
    if len(comment) > COMMENT_MAX:
        raise HTTPException(400, f"Keep the comment under {COMMENT_MAX:,} characters")
    analyst = str(user.id)
    doc = {**sheet, "individual": individual, "overall": overall, "comment": comment, "project_id": project_id,
           "analyst_id": analyst, "analyst_name": await _name_of(user), "updated_at": _now()}
    async with _scores_lock:
        await db_module.db.collection(SCORES).document(_score_id(project_id, analyst)).set(doc)
    return {"ok": True, "team": team_score(sheet) if has_rubric(sheet) else None,
            "individual": {u: sheet_score(doc, u) for u in members}}


@router.delete("/projects/{project_id}/score")
async def withdraw_score(project_id: str, user: User = Depends(require_judge)):
    """Take your scores for a group back out of the averages. The sheet is
    kept in WITHDRAWN, so a slip can be undone by hand."""
    sid = _score_id(project_id, str(user.id))
    async with _scores_lock:
        ref = db_module.db.collection(SCORES).document(sid)
        snap = await ref.get()
        if not snap.exists:
            raise HTTPException(404, "You haven't scored this group")
        await _archive_sheet(sid, snap.to_dict() or {})
        await ref.delete()
    return {"ok": True}


async def _archive_sheet(sid: str, sheet: Dict[str, Any]) -> None:
    stamp = _now()
    await db_module.db.collection(WITHDRAWN).document(f"{sid}__{stamp.strftime('%Y%m%dT%H%M%S%f')}").set(
        {**sheet, "withdrawn_at": stamp})


class OverallIn(BaseModel):
    overall: Optional[float] = None      # out of OVERALL_MAX, or None to clear


@router.put("/members/{member_uid}/score")
async def score_member(member_uid: str, req: OverallIn, user: User = Depends(require_judge)):
    """Give one person an overall score (or clear it), straight from the
    ranking. It goes on your sheet for their group, beside any rubric scores."""
    if req.overall is not None and not 0 <= req.overall <= OVERALL_MAX:
        raise HTTPException(400, f"Give a score between 0 and {OVERALL_MAX:g}")
    projects = await _all_projects()
    pid = next((p for p, g in projects.items() if member_uid in (g.get("members") or [])), None)
    if pid is None:
        raise HTTPException(400, "They aren't in a group, so there's nothing to score them on yet")
    analyst = str(user.id)
    name = await _name_of(user)
    sid = _score_id(pid, analyst)
    async with _scores_lock:
        ref = db_module.db.collection(SCORES).document(sid)
        snap = await ref.get()
        sheet = (snap.to_dict() or {}) if snap.exists else {
            **{k: None for k in RUBRIC}, "individual": {}, "comment": "", "project_id": pid, "analyst_id": analyst}
        overall = dict(sheet.get("overall") or {})
        if req.overall is None:
            overall.pop(member_uid, None)
        else:
            overall[member_uid] = round(float(req.overall), 2)
        sheet.update({"overall": overall, "analyst_name": name, "updated_at": _now()})
        if not has_rubric(sheet) and not overall:
            if snap.exists:              # nothing left on the sheet
                await _archive_sheet(sid, snap.to_dict() or {})
                await ref.delete()
        else:
            await ref.set(sheet)
    return {"ok": True, "overall": overall.get(member_uid), "score": sheet_score(sheet, member_uid)}


class DecisionIn(BaseModel):
    decision: Optional[str] = None       # "accept", "reject", or None to clear


@router.put("/decisions/{member_uid}")
async def set_decision(member_uid: str, req: DecisionIn, user: User = Depends(require_judge)):
    """Flag a member accept or reject (or clear it). Only a flag for now."""
    if req.decision is not None and req.decision not in DECISION_VALUES:
        raise HTTPException(400, "Choose accept or reject")
    if member_uid not in await _roster():
        raise HTTPException(404, "That person isn't in the Bootcamp")
    name, now = await _name_of(user), _now()
    async with _scores_lock:
        ref = db_module.db.collection(DECISIONS).document(member_uid)
        snap = await ref.get()
        history = list(((snap.to_dict() or {}).get("history") or []) if snap.exists else [])
        history.append({"decision": req.decision, "by": str(user.id), "by_name": name, "at": now})
        # Cleared flags keep their document, so the history of who changed what stays.
        await ref.set({"decision": req.decision, "by": str(user.id), "by_name": name, "at": now,
                       "history": history[-DECISION_HISTORY:]})
    return {"ok": True, "decision": req.decision, "by_name": name if req.decision else ""}
