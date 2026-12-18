"""The Bootcamp board: who sees it, who writes it, and the files on it."""
import asyncio
import io
import itertools

import pytest
from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from app import bootcamp as bc
from app import db as db_module
from app import membership as mb
from app.models import User

ADMIN = User(id="adm", username="admin", is_admin=True)
ANALYST = User(id="an1", username="warren")
CAMPER = User(id="bc1", username="amy")
MEMBER = User(id="gm1", username="gus")


# ── A small in-memory Firestore and storage bucket ──────────────────────────

class _Doc:
    def __init__(self, store, doc_id):
        self._store, self.id = store, doc_id

    @property
    def exists(self):
        return self.id in self._store

    def to_dict(self):
        return dict(self._store[self.id]) if self.exists else None


class _Ref:
    def __init__(self, store, doc_id):
        self._store, self.id = store, doc_id

    async def get(self):
        return _Doc(self._store, self.id)

    async def set(self, data, merge=False):
        self._store[self.id] = {**(self._store.get(self.id) or {}), **data} if merge else dict(data)

    async def update(self, patch):
        self._store[self.id].update(patch)

    async def delete(self):
        self._store.pop(self.id, None)


class _Query:
    def __init__(self, store, keep):
        self._store, self._keep = store, keep

    def select(self, _fields):
        return self

    async def get(self):
        return [_Doc(self._store, k) for k, v in list(self._store.items()) if self._keep(v)]


class _Coll:
    _ids = itertools.count(1)

    def __init__(self, store, db):
        self._store, self._db = store, db

    def document(self, doc_id=None):
        return _Ref(self._store, doc_id or f"p{next(self._ids)}")

    async def get(self):
        self._db.scans.append(self)
        return [_Doc(self._store, k) for k in list(self._store)]

    def where(self, filter):
        f, op, value = filter.field_path, filter.op_string, filter.value
        assert op in ("in", "==")
        return _Query(self._store, lambda d: d.get(f) in value if op == "in" else d.get(f) == value)


class _DB:
    def __init__(self):
        self.collections = {}
        self.scans = []            # whole-collection reads, to keep an eye on them
        self.batched = 0

    def collection(self, name):
        coll = _Coll(self.collections.setdefault(name, {}), self)
        coll.name = name
        return coll

    async def get_all(self, refs, field_paths=None):
        self.batched += 1
        for ref in refs:
            doc = _Doc(ref._store, ref.id)
            if doc.exists and field_paths:
                data = {k: v for k, v in ref._store[ref.id].items() if k in field_paths}
                doc = type("D", (), {"id": ref.id, "exists": True, "to_dict": lambda self, d=data: dict(d)})()
            yield doc


class _Blob:
    def __init__(self, bucket, name):
        self._bucket, self.name = bucket, name

    def upload_from_string(self, data, content_type=None):
        self._bucket.blobs[self.name] = (data, content_type)

    def download_as_bytes(self):
        return self._bucket.blobs[self.name][0]

    def delete(self):
        self._bucket.blobs.pop(self.name)


class _Bucket:
    def __init__(self):
        self.blobs = {}

    def blob(self, name):
        return _Blob(self, name)


@pytest.fixture
def db(monkeypatch):
    fake = _DB()
    fake.collections["users"] = {
        "an1": {"username": "warren", "full_name": "Warren Jin", "membership": mb.M_QUANT_ANALYST},
        "bc1": {"username": "amy", "full_name": "Amy", "membership": mb.M_QUANT_BOOTCAMP},
        "gm1": {"username": "gus", "membership": mb.M_MEMBER},
        "adm": {"username": "admin"},
    }
    monkeypatch.setattr(db_module, "db", fake)
    bc._profile_cache.clear()
    bc._bootcamp_cache.clear()
    bucket = _Bucket()
    monkeypatch.setattr(db_module, "bucket", bucket, raising=False)
    fake.bucket = bucket
    return fake


def run(coro):
    return asyncio.run(coro)


def _upload(name, data=b"%PDF-1.4 slides", content_type="application/pdf"):
    return UploadFile(file=io.BytesIO(data), filename=name, headers=Headers({"content-type": content_type}))


def _post(user=ANALYST, kind="lecture", title="Session 1: Intro to ML", body="Slides below."):
    return run(bc.create_post(bc.PostIn(kind=kind, title=title, body=body), user))["post"]


def _body(response):
    async def read():
        return b"".join([chunk async for chunk in response.body_iterator])
    return run(read())


# ── Who sees it ─────────────────────────────────────────────────────────────

class TestAccess:
    def test_analysts_and_admins_write_bootcampers_read_everyone_else_is_out(self, db):
        assert run(bc.access_of(ANALYST)) == bc.ACCESS_EDITOR
        assert run(bc.access_of(ADMIN)) == bc.ACCESS_EDITOR
        assert run(bc.access_of(CAMPER)) == bc.ACCESS_READER
        assert run(bc.access_of(MEMBER)) is None
        assert run(bc.access_of(None)) is None

    def test_general_members_are_turned_away_from_everything(self, db):
        for check in (bc.require_reader, bc.require_editor):
            with pytest.raises(HTTPException) as exc:
                run(check(MEMBER))
            assert exc.value.status_code == 403

    def test_bootcampers_cannot_post(self, db):
        assert run(bc.require_reader(CAMPER)) is CAMPER
        with pytest.raises(HTTPException) as exc:
            run(bc.require_editor(CAMPER))
        assert "Only Analysts" in exc.value.detail

    def test_the_access_endpoint_says_whether_to_show_the_link(self, db):
        assert run(bc.my_access(CAMPER)) == {"access": "reader"}
        assert run(bc.my_access(MEMBER)) == {"access": None}

    def test_a_legacy_bootcamp_track_counts(self, db):
        db.collections["users"]["old"] = {"username": "old", "track": "Quant Bootcamp"}
        assert run(bc.access_of(User(id="old", username="old"))) == bc.ACCESS_READER


# ── Posts ───────────────────────────────────────────────────────────────────

class TestPosts:
    def test_post_and_everyone_on_the_bootcamp_sees_it_newest_first(self, db):
        first = _post(title="Welcome to the Bootcamp", kind="announcement")
        second = _post(title="Session 1: Intro to ML")
        out = run(bc.list_posts(CAMPER))
        assert [p["title"] for p in out["posts"]] == ["Session 1: Intro to ML", "Welcome to the Bootcamp"]
        assert out["can_edit"] is False and run(bc.list_posts(ANALYST))["can_edit"] is True
        assert second["author_name"] == "Warren Jin" and first["kind"] == "announcement"
        assert len(out["sessions"]) == 6

    @pytest.mark.parametrize("req,words", [
        (bc.PostIn(kind="lecture", title="   "), "title"),
        (bc.PostIn(kind="memo", title="X"), "lecture or an announcement"),
        (bc.PostIn(kind="lecture", title="x" * 151), "under 150"),
        (bc.PostIn(kind="lecture", title="X", body="y" * 10_001), "under 10,000")])
    def test_bad_posts_are_refused(self, db, req, words):
        with pytest.raises(HTTPException) as exc:
            run(bc.create_post(req, ANALYST))
        assert words in exc.value.detail

    def test_any_analyst_can_edit_and_the_edit_is_signed(self, db):
        p = _post()
        db.collections["users"]["an2"] = {"username": "hao", "full_name": "Hao", "membership": mb.M_QUANT_ANALYST}
        out = run(bc.update_post(p["id"], bc.PostIn(kind="lecture", title="Session 1 (updated)", body="New"),
                                 User(id="an2", username="hao")))["post"]
        assert out["title"] == "Session 1 (updated)" and out["updated_by_name"] == "Hao"
        assert out["author_name"] == "Warren Jin"           # still theirs

    def test_deleting_a_post_takes_its_files_with_it(self, db):
        p = _post()
        run(bc.attach_file(p["id"], _upload("slides.pdf"), ANALYST))
        assert len(db.bucket.blobs) == 1
        run(bc.delete_post(p["id"], ANALYST))
        assert db.bucket.blobs == {} and run(bc.list_posts(CAMPER))["posts"] == []
        with pytest.raises(HTTPException) as exc:
            run(bc.delete_post(p["id"], ANALYST))
        assert exc.value.status_code == 404


# ── Files ───────────────────────────────────────────────────────────────────

class TestFiles:
    def test_attach_and_a_bootcamper_downloads_it(self, db):
        p = _post()
        post = run(bc.attach_file(p["id"], _upload("Week 1 slides.pdf"), ANALYST))["post"]
        f = post["files"][0]
        assert f["name"] == "Week 1 slides.pdf" and f["size"] == len(b"%PDF-1.4 slides")
        assert "blob" not in f                               # storage paths stay on the server
        resp = run(bc.download_file(p["id"], f["id"], user=CAMPER))
        assert _body(resp) == b"%PDF-1.4 slides"
        assert resp.media_type == "application/pdf"
        assert 'attachment; filename="Week 1 slides.pdf"' in resp.headers["content-disposition"]
        assert resp.headers["cache-control"] == "no-store"

    def test_names_are_made_safe(self, db):
        p = _post()
        post = run(bc.attach_file(p["id"], _upload('../../etc/pass"wd <x>.ipynb', b"{}", "application/json"),
                                  ANALYST))["post"]
        name = post["files"][0]["name"]
        assert name.endswith(".ipynb") and "/" not in name and '"' not in name and "<" not in name
        assert all(path.startswith(f"bootcamp/{p['id']}/") for path in db.bucket.blobs)

    @pytest.mark.parametrize("name,data,words", [
        ("virus.exe", b"MZ", "can't be attached"),
        ("noext", b"x", "can't be attached"),
        ("empty.pdf", b"", "empty")])
    def test_odd_files_are_refused(self, db, name, data, words):
        p = _post()
        with pytest.raises(HTTPException) as exc:
            run(bc.attach_file(p["id"], _upload(name, data), ANALYST))
        assert words in exc.value.detail

    def test_files_over_the_limit_are_refused(self, db, monkeypatch):
        monkeypatch.setattr(bc, "FILE_MAX_BYTES", 10)
        p = _post()
        with pytest.raises(HTTPException) as exc:
            run(bc.attach_file(p["id"], _upload("big.pdf", b"x" * 11), ANALYST))
        assert "up to" in exc.value.detail
        assert db.bucket.blobs == {}

    def test_removing_a_file(self, db):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("a.pdf"), ANALYST))["post"]["files"][0]
        run(bc.attach_file(p["id"], _upload("b.pdf"), ANALYST))
        post = run(bc.remove_file(p["id"], f["id"], ANALYST))["post"]
        assert [x["name"] for x in post["files"]] == ["b.pdf"] and len(db.bucket.blobs) == 1
        with pytest.raises(HTTPException) as exc:
            run(bc.download_file(p["id"], f["id"], user=CAMPER))
        assert exc.value.status_code == 404


class TestPages:
    def test_the_homepage_and_the_members_schedule_link_to_it(self):
        from pathlib import Path
        root = Path(bc.__file__).parent
        assert 'id="bootcampLink"' in (root / "templates" / "index.html").read_text()
        assert "/bootcamp/access" in (root / "static" / "landing.js").read_text()
        assert 'href="/bootcamp"' in (root / "static" / "apply.js").read_text()

    def test_the_route_is_registered(self):
        from app.main import app
        paths = {getattr(r, "path", "") for r in app.routes}
        assert {"/bootcamp", "/bootcamp/posts", "/bootcamp/posts/{post_id}/files/{file_id}"} <= paths


# ── Emailing a post ─────────────────────────────────────────────────────────

@pytest.fixture
def outbox(db, monkeypatch):
    sent = []

    async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, **_):
        sent.append({"to": to, "subject": subject, "title": title, "body": body_html, "cta": cta_url})
        return "fail" not in to
    monkeypatch.setattr(bc.mailer, "send_email", fake_send)
    bc._email_locks.clear()
    users = db.collections["users"]
    for i in range(1, 11):          # ten more Bootcamp members
        users[f"m{i}"] = {"username": f"m{i}", "full_name": f"Member {i}", "email": f"m{i}@gmail.com",
                          "membership": mb.M_QUANT_BOOTCAMP}
    users["bc1"]["email"] = "amy@gmail.com"
    db.collections.setdefault("applications", {})["bc1"] = {"oxford_email": "amy@ox.ac.uk"}
    return sent


def _email_all(post_id, again=False):
    out, first = None, True
    while True:
        out = run(bc.email_post(post_id, bc.EmailRequest(again=again and first), ANALYST))
        first = False
        if not out["remaining"]:
            return out


class TestEmail:
    def test_every_member_gets_it_once_in_batches(self, db, outbox):
        p = _post(body="Read chapter 1.\n\nNotebook: https://colab.research.google.com/x")
        first = run(bc.email_post(p["id"], bc.EmailRequest(), ANALYST))
        assert len(outbox) == bc.EMAIL_BATCH and first["remaining"] == 11 - bc.EMAIL_BATCH
        out = _email_all(p["id"])
        assert len(outbox) == 11                                   # Amy and ten more, nobody twice
        assert len({m["to"] for m in outbox}) == 11
        assert out["post"]["email"]["done"] and out["post"]["email"]["sent"] == 11
        assert all("gus" not in m["to"] and "warren" not in m["to"] for m in outbox)   # members only

    def test_the_email_itself(self, db, outbox):
        p = _post(body="Read chapter 1.\n\nNotebook: https://colab.research.google.com/x")
        run(bc.attach_file(p["id"], _upload("slides.pdf"), ANALYST))
        _email_all(p["id"])
        amy = next(m for m in outbox if "amy" in m["to"])
        assert amy["to"] == "amy@ox.ac.uk, amy@gmail.com"          # Oxford and personal
        assert amy["subject"] == "Quant Bootcamp: Session 1: Intro to ML" and amy["title"] == "New lecture"
        assert "<p>Hi Amy,</p>" in amy["body"] and "slides.pdf" in amy["body"]
        assert '<a href="https://colab.research.google.com/x">' in amy["body"]
        assert amy["cta"].endswith("/bootcamp")

    def test_opted_out_addresses_are_left_off(self, db, outbox):
        db.collections["users"]["bc1"]["email_opt_out"] = ["amy@gmail.com"]
        _email_all(_post()["id"])
        assert next(m for m in outbox if "amy" in m["to"])["to"] == "amy@ox.ac.uk"

    def test_a_second_send_needs_again_and_failures_are_counted(self, db, outbox):
        db.collections["users"]["m3"]["email"] = "fail@gmail.com"
        p = _post()
        out = _email_all(p["id"])
        assert out["post"]["email"]["failed"] == 1 and out["post"]["email"]["sent"] == 10
        with pytest.raises(HTTPException) as exc:
            run(bc.email_post(p["id"], bc.EmailRequest(), ANALYST))
        assert exc.value.status_code == 409
        outbox.clear()
        _email_all(p["id"], again=True)
        assert len(outbox) == 11

    def test_only_analysts_see_the_email_record(self, db, outbox):
        p = _post()
        _email_all(p["id"])
        assert "email" not in run(bc.list_posts(CAMPER))["posts"][0]
        staff = run(bc.list_posts(ANALYST))
        assert staff["posts"][0]["email"]["sent"] == 11 and staff["member_count"] == 11


# ── Viewing without downloading ─────────────────────────────────────────────

class TestView:
    def test_which_files_open_where(self):
        assert bc.viewer_of("slides.pdf", 1) == "browser" and bc.viewer_of("plot.PNG", 1) == "browser"
        assert bc.viewer_of("deck.pptx", 2_700_000) == "office" and bc.viewer_of("sheet.xlsx", 1) == "office"
        assert bc.viewer_of("deck.pptx", 11 * 1024 * 1024) is None          # too big for the Office viewer
        assert bc.viewer_of("sheet.xlsx", 6 * 1024 * 1024) is None
        assert bc.viewer_of("intro.ipynb", 1) is None and bc.viewer_of("code.zip", 1) is None

    def test_a_pdf_opens_in_the_browser(self, db):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("slides.pdf"), ANALYST))["post"]["files"][0]
        assert f["view"] == "browser"
        r = run(bc.view_file(p["id"], f["id"], CAMPER))
        assert r.status_code == 303 and r.headers["location"].endswith(f"/files/{f['id']}?inline=1")
        resp = run(bc.download_file(p["id"], f["id"], inline=True, user=CAMPER))
        assert resp.headers["content-disposition"].startswith("inline;") and resp.media_type == "application/pdf"
        assert resp.headers["x-content-type-options"] == "nosniff"

    def test_text_is_shown_as_text(self, db):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("model.py", b"print(1)", "text/x-python"), ANALYST))["post"]["files"][0]
        resp = run(bc.download_file(p["id"], f["id"], inline=True, user=CAMPER))
        assert resp.media_type.startswith("text/plain")

    def test_powerpoint_opens_in_the_office_viewer_through_a_short_link(self, db):
        from urllib.parse import parse_qs, unquote, urlparse
        p = _post()
        pptx = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        f = run(bc.attach_file(p["id"], _upload("Session 1.pptx", b"PK deck", pptx), ANALYST))["post"]["files"][0]
        assert f["view"] == "office"
        r = run(bc.view_file(p["id"], f["id"], CAMPER))
        loc = r.headers["location"]
        assert loc.startswith(bc.OFFICE_VIEWER)
        src = parse_qs(urlparse(loc).query)["src"][0]
        assert src.startswith(f"{bc.BASE_URL}/bootcamp/shared/") and src.endswith("/Session%201.pptx")
        token = src.split("/shared/")[1].split("/")[0]
        resp = run(bc.shared_file(token, unquote(src.rsplit("/", 1)[1])))      # what Microsoft fetches
        assert _body(resp) == b"PK deck" and resp.headers["content-disposition"].startswith("inline;")

    def test_a_view_link_is_for_one_file_and_cannot_sign_anyone_in(self, db, monkeypatch):
        from app import auth
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("a.pptx", b"PK"), ANALYST))["post"]["files"][0]
        token = bc._view_token(p["id"], f["id"])
        assert run(auth.get_user_from_token(token)) is None
        login = auth.create_token("bc1")
        with pytest.raises(HTTPException) as exc:
            run(bc.shared_file(login, "a.pptx"))                  # a sign-in token opens nothing
        assert exc.value.status_code == 404
        with pytest.raises(HTTPException):
            run(bc.shared_file(token[:-3] + "abc", "a.pptx"))     # tampered

    def test_view_links_expire(self, db, monkeypatch):
        import datetime as dt
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("a.pptx", b"PK"), ANALYST))["post"]["files"][0]
        real_now = bc._now
        monkeypatch.setattr(bc, "_now", lambda: real_now() - dt.timedelta(seconds=bc.VIEW_LINK_SECONDS + 60))
        token = bc._view_token(p["id"], f["id"])
        monkeypatch.setattr(bc, "_now", real_now)
        with pytest.raises(HTTPException) as exc:
            run(bc.shared_file(token, "a.pptx"))
        assert "expired" in exc.value.detail

    def test_zips_cannot_be_viewed(self, db):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("code.zip", b"PK"), ANALYST))["post"]["files"][0]
        with pytest.raises(HTTPException) as exc:
            run(bc.view_file(p["id"], f["id"], CAMPER))
        assert "download it instead" in exc.value.detail


class TestDirectLinks:
    """With credentials that can sign, files come straight from storage."""

    @pytest.fixture
    def signing(self, db, monkeypatch):
        calls = []

        def generate_signed_url(self, **kw):
            calls.append((self.name, kw))
            return f"https://storage.example/{self.name}?sig=1"
        monkeypatch.setattr(_Blob, "generate_signed_url", generate_signed_url, raising=False)
        return calls

    def test_downloads_redirect_to_a_short_lived_storage_link(self, db, signing):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("Week 1.pdf"), ANALYST))["post"]["files"][0]
        r = run(bc.download_file(p["id"], f["id"], user=CAMPER))
        assert r.status_code == 303 and r.headers["location"].startswith("https://storage.example/bootcamp/")
        assert r.headers["cache-control"] == "no-store"
        kw = signing[-1][1]
        assert kw["response_disposition"].startswith('attachment; filename="Week 1.pdf"')
        assert kw["expiration"].total_seconds() == bc.DIRECT_LINK_SECONDS

    def test_viewing_in_the_browser_asks_storage_to_show_it(self, db, signing):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("model.py", b"x=1", "text/x-python"), ANALYST))["post"]["files"][0]
        r = run(bc.view_file(p["id"], f["id"], CAMPER))
        assert r.headers["location"].startswith("https://storage.example/")
        kw = signing[-1][1]
        assert kw["response_disposition"].startswith("inline;") and kw["response_type"].startswith("text/plain")

    def test_the_office_viewer_still_gets_the_server_link(self, db, signing):
        p = _post()
        f = run(bc.attach_file(p["id"], _upload("deck.pptx", b"PK"), ANALYST))["post"]["files"][0]
        r = run(bc.view_file(p["id"], f["id"], CAMPER))
        assert r.headers["location"].startswith(bc.OFFICE_VIEWER) and "storage.example" not in r.headers["location"]

    def test_outsiders_never_get_a_link(self, db, signing):
        with pytest.raises(HTTPException):
            run(bc.require_reader(MEMBER))


class TestSpeed:
    """No request scans every account or application; members come from one
    query and one batched read, kept for a few minutes."""

    def _scanned(self, db):
        return {c.name for c in db.scans}

    def test_no_page_scans_the_users_or_applications(self, db):
        db.collections.setdefault("applications", {})["bc1"] = {"oxford_email": "amy@ox.ac.uk", "cv_text": "x" * 1000}
        run(bc.list_posts(ANALYST))
        run(bc.attendance(ANALYST))
        run(bc.attendance(CAMPER))
        run(bc.list_projects(CAMPER))
        run(bc.mark_attendance("2026-10-25", bc.AttendanceIn(marks={"bc1": "present"}), ANALYST))
        assert not self._scanned(db) & {"users", "applications"}

    def test_the_bootcamp_is_read_once_then_kept(self, db):
        run(bc.list_posts(ANALYST))
        first = db.batched
        run(bc.list_posts(ANALYST))
        run(bc.list_projects(CAMPER))
        assert db.batched == first                 # no more reads for the members

    def test_attendance_reads_all_six_sessions_at_once(self, db):
        bc._bootcamp_cache.clear()
        before = db.batched
        run(bc._registers())
        assert db.batched == before + 1

    def test_someone_new_can_be_marked_without_waiting_for_the_cache(self, db):
        run(bc.attendance(ANALYST))                # caches the Bootcamp
        db.collections["users"]["new"] = {"username": "new", "membership": mb.M_QUANT_BOOTCAMP}
        run(bc.mark_attendance("2026-10-25", bc.AttendanceIn(marks={"new": "present"}), ANALYST))


# ── Attendance ──────────────────────────────────────────────────────────────

S1, S2, S3 = "2026-10-25", "2026-11-01", "2026-11-08"


def _mark(session, marks, user=ANALYST):
    return run(bc.mark_attendance(session, bc.AttendanceIn(marks=marks), user))


@pytest.fixture
def roster(db):
    db.collections["users"]["bc2"] = {"username": "ben", "full_name": "Ben Ng", "membership": mb.M_QUANT_BOOTCAMP}
    db.collections.setdefault("applications", {})["bc1"] = {"oxford_email": "amy@ox.ac.uk"}
    return db


class TestAttendance:
    def test_the_percentage(self):
        s = bc.attendance_summary
        assert s({}) == {"attended": 0, "counted": 0, "percent": None}
        assert s({S1: "present", S2: "late", S3: "absent"}) == {"attended": 1.8, "counted": 3, "percent": 60}
        assert s({S1: "late"})["percent"] == 80                                                    # late is 0.8
        assert s({S1: "present", S2: "excused"}) == {"attended": 1, "counted": 1, "percent": 100}   # excused doesn't count

    def test_analysts_mark_and_see_everyone(self, roster):
        _mark(S1, {"bc1": "present", "bc2": "absent"})
        _mark(S2, {"bc1": "late"})
        out = run(bc.attendance(ANALYST))
        assert out["can_edit"] and len(out["sessions"]) == 6
        people = {m["name"]: m for m in out["members"]}
        assert set(people) == {"Amy", "Ben Ng"}                         # Bootcamp members only
        assert people["Amy"]["marks"] == {S1: "present", S2: "late"} and people["Amy"]["percent"] == 90
        assert people["Amy"]["email"] == "amy@ox.ac.uk"
        assert people["Ben Ng"]["percent"] == 0

    def test_a_member_sees_only_their_own(self, roster):
        _mark(S1, {"bc1": "present", "bc2": "absent"})
        _mark(S2, {"bc1": "absent"})
        mine = run(bc.attendance(CAMPER))
        assert mine["can_edit"] is False and "members" not in mine
        assert mine["mine"] == {"marks": {S1: "present", S2: "absent"}, "attended": 1, "counted": 2, "percent": 50}

    def test_members_and_outsiders_cannot_mark(self, roster):
        for who in (CAMPER, MEMBER):
            with pytest.raises(HTTPException) as exc:
                run(bc.require_editor(who))
            assert exc.value.status_code == 403
        with pytest.raises(HTTPException):
            run(bc.require_reader(MEMBER))

    def test_marking_keeps_the_rest_and_can_clear(self, roster):
        _mark(S1, {"bc1": "present", "bc2": "present"})
        out = _mark(S1, {"bc2": "late"})
        assert out["marks"] == {"bc1": "present", "bc2": "late"}
        assert _mark(S1, {"bc1": None})["marks"] == {"bc2": "late"}
        assert db_module.db.collections["bootcamp_attendance"][S1]["updated_by_name"] == "Warren Jin"

    @pytest.mark.parametrize("session,marks,words", [
        ("2026-12-25", {"bc1": "present"}, "No such session"),
        (S1, {"bc1": "here"}, "present, late, absent or excused"),
        (S1, {"gm1": "present"}, "isn't in the Bootcamp")])
    def test_bad_marks_are_refused(self, roster, session, marks, words):
        with pytest.raises(HTTPException) as exc:
            _mark(session, marks)
        assert words in exc.value.detail

    def test_someone_who_leaves_keeps_their_record_on_the_register(self, roster):
        _mark(S1, {"bc2": "present"})
        roster.collections["users"]["bc2"]["membership"] = mb.M_MEMBER
        bc._bootcamp_cache.clear()
        names = [m["name"] for m in run(bc.attendance(ANALYST))["members"]]
        assert "Ben Ng" in names                       # under their own name
        del roster.collections["users"]["bc2"]         # ...unless the account itself is gone
        bc._bootcamp_cache.clear()
        assert "(no longer in the Bootcamp)" in [m["name"] for m in run(bc.attendance(ANALYST))["members"]]
        _mark(S1, {"bc2": None})                       # and their mark can still be cleared


# ── Group projects ──────────────────────────────────────────────────────────

BEN = User(id="bc2", username="ben")
CY = User(id="bc3", username="cy")


@pytest.fixture
def campers(db):
    users = db.collections["users"]
    users["bc2"] = {"username": "ben", "full_name": "Ben Ng", "membership": mb.M_QUANT_BOOTCAMP, "email": "ben@gmail.com"}
    users["bc3"] = {"username": "cy", "full_name": "Cy Li", "membership": mb.M_QUANT_BOOTCAMP}
    db.collections.setdefault("applications", {}).update({
        "bc1": {"oxford_email": "amy@ox.ac.uk"}, "bc2": {"oxford_email": "ben@ox.ac.uk"}, "bc3": {"oxford_email": "cy@ox.ac.uk"}})
    return db


def _start(user=CAMPER, name="Options pricing with ML", desc="Calibrating a vol surface."):
    return run(bc.create_project(bc.ProjectIn(name=name, description=desc), user))


def _projects(user):
    return run(bc.list_projects(user))


def _mine(user):
    return next(p for p in _projects(user)["projects"] if p["is_member"])


class TestProjects:
    def test_start_one_and_everyone_sees_it_with_oxford_emails(self, campers):
        out = _start()
        assert len(out["code"]) == 6
        seen = _projects(BEN)["projects"][0]
        assert seen["name"] == "Options pricing with ML" and seen["owner_name"] == "Amy"
        assert seen["members"] == [{"uid": "bc1", "name": "Amy", "email": "amy@ox.ac.uk", "is_owner": True}]
        assert "code" not in seen and "requests" not in seen          # the code is the owner's
        assert _mine(CAMPER)["code"] == out["code"]
        assert _projects(ANALYST)["projects"][0]["name"] == seen["name"]   # Analysts see them too

    def test_only_bootcamp_members_start_or_join(self, campers):
        for who in (ANALYST, MEMBER):
            with pytest.raises(HTTPException) as exc:
                run(bc.require_member(who))
            assert exc.value.status_code == 403

    def test_joining_with_the_code(self, campers):
        code = _start()["code"]
        out = run(bc.join_with_code(bc.JoinCode(code=f" {code.lower()} "), BEN))
        assert out["name"] == "Options pricing with ML"
        assert [m["name"] for m in _mine(BEN)["members"]] == ["Amy", "Ben Ng"]
        assert _mine(BEN)["members"][1]["email"] == "ben@ox.ac.uk"
        with pytest.raises(HTTPException) as exc:
            run(bc.join_with_code(bc.JoinCode(code="ZZZZZZ"), CY))
        assert exc.value.status_code == 404

    def test_request_then_the_owner_accepts_or_declines(self, campers):
        pid = _start()["id"]
        run(bc.request_to_join(pid, BEN))
        run(bc.request_to_join(pid, CY))
        assert _projects(BEN)["projects"][0]["requested"] is True
        reqs = _mine(CAMPER)["requests"]
        assert [r["name"] for r in reqs] == ["Ben Ng", "Cy Li"] and reqs[0]["email"] == "ben@ox.ac.uk"
        with pytest.raises(HTTPException) as exc:
            run(bc.decide_request(pid, "bc2", bc.RequestDecision(accept=True), BEN))   # only the owner
        assert exc.value.status_code == 403
        run(bc.decide_request(pid, "bc2", bc.RequestDecision(accept=True), CAMPER))
        run(bc.decide_request(pid, "bc3", bc.RequestDecision(accept=False), CAMPER))
        mine = _mine(CAMPER)
        assert [m["uid"] for m in mine["members"]] == ["bc1", "bc2"] and mine["requests"] == []
        assert not any(p["is_member"] for p in _projects(CY)["projects"])

    def test_cancelling_a_request(self, campers):
        pid = _start()["id"]
        run(bc.request_to_join(pid, BEN))
        run(bc.cancel_request(pid, BEN))
        assert _mine(CAMPER)["requests"] == []

    def test_one_project_at_a_time_and_joining_withdraws_other_requests(self, campers):
        a = _start()
        b = _start(BEN, name="Pairs trading")
        run(bc.request_to_join(b["id"], CY))
        with pytest.raises(HTTPException) as exc:
            _start(CAMPER, name="Second one")
        assert "already in a project" in exc.value.detail
        with pytest.raises(HTTPException):
            run(bc.request_to_join(b["id"], CAMPER))
        run(bc.join_with_code(bc.JoinCode(code=a["code"]), CY))      # Cy joins Amy's instead
        assert _mine(BEN)["requests"] == []                          # so the request to Ben's is gone

    def test_an_accept_after_they_joined_elsewhere_is_refused(self, campers):
        a, b = _start(), _start(BEN, name="Pairs trading")
        run(bc.request_to_join(a["id"], CY))
        run(bc.request_to_join(b["id"], CY))
        run(bc.decide_request(b["id"], "bc3", bc.RequestDecision(accept=True), BEN))
        assert _mine(CAMPER)["requests"] == []                       # withdrawn when Cy joined Ben's

    def test_only_the_owner_renames_and_the_name_can_change(self, campers):
        pid = _start()["id"]
        run(bc.join_with_code(bc.JoinCode(code=_mine(CAMPER)["code"]), BEN))
        with pytest.raises(HTTPException):
            run(bc.update_project(pid, bc.ProjectIn(name="Mine now"), BEN))
        run(bc.update_project(pid, bc.ProjectIn(name="Vol surfaces", description="New plan"), CAMPER))
        p = _mine(BEN)
        assert (p["name"], p["description"]) == ("Vol surfaces", "New plan")
        with pytest.raises(HTTPException) as exc:
            run(bc.update_project(pid, bc.ProjectIn(name="  "), CAMPER))
        assert "name" in exc.value.detail

    def test_a_new_code_retires_the_old_one(self, campers):
        a = _start()
        new = run(bc.new_code(a["id"], CAMPER))["code"]
        assert new != a["code"]
        with pytest.raises(HTTPException):
            run(bc.join_with_code(bc.JoinCode(code=a["code"]), BEN))
        run(bc.join_with_code(bc.JoinCode(code=new), BEN))

    def test_leaving_hands_over_and_the_last_one_out_removes_it(self, campers):
        a = _start()
        run(bc.join_with_code(bc.JoinCode(code=a["code"]), BEN))
        run(bc.join_with_code(bc.JoinCode(code=a["code"]), CY))
        assert run(bc.leave_project(a["id"], CAMPER))["removed"] is False
        p = _mine(BEN)
        assert p["owner"] == "bc2" and p["is_owner"] and [m["uid"] for m in p["members"]] == ["bc2", "bc3"]
        assert not any(x["is_member"] for x in _projects(CAMPER)["projects"])
        run(bc.leave_project(a["id"], CY))
        assert run(bc.leave_project(a["id"], BEN))["removed"] is True
        assert _projects(BEN)["projects"] == []
        _start()                                                     # free to start another

    def test_analysts_can_remove_a_project(self, campers):
        a = _start()
        with pytest.raises(HTTPException):
            run(bc.require_editor(CAMPER))
        run(bc.remove_project(a["id"], ANALYST))
        assert _projects(CAMPER)["projects"] == []


class TestUndecided:
    def test_everyone_starts_undecided_and_leaves_the_list_on_joining(self, campers):
        names = lambda: [m["name"] for m in _projects(BEN)["undecided"]]  # noqa: E731
        assert names() == ["Amy", "Ben Ng", "Cy Li"]                    # Bootcamp members only, by name
        a = _start()
        assert names() == ["Ben Ng", "Cy Li"]
        run(bc.join_with_code(bc.JoinCode(code=a["code"]), BEN))
        out = _projects(CY)
        assert [m["name"] for m in out["undecided"]] == ["Cy Li"] and out["undecided"][0]["email"] == "cy@ox.ac.uk"
        run(bc.leave_project(a["id"], BEN))
        assert names() == ["Ben Ng", "Cy Li"]                            # back on the list after leaving
        assert [m["name"] for m in _projects(ANALYST)["undecided"]] == ["Ben Ng", "Cy Li"]


# ── Analysts organising the groups ──────────────────────────────────────────


class TestAnalystGroups:
    def _group(self, name="Group 1"):
        return run(bc.create_group(bc.ProjectIn(name=name, description="Momentum"), ANALYST))["id"]

    def _members(self, viewer, gid):
        return [m["uid"] for m in next(p for p in _projects(viewer)["projects"] if p["id"] == gid)["members"]]

    def test_an_analyst_group_starts_empty_and_is_run_by_the_analysts(self, campers):
        gid = self._group()
        p = next(x for x in _projects(ANALYST)["projects"] if x["id"] == gid)
        assert p["members"] == [] and p["owner"] is None and p["managed"] and p["can_manage"]
        assert len(p["code"]) == 6                            # Analysts see every group's code
        seen = next(x for x in _projects(CAMPER)["projects"] if x["id"] == gid)
        assert "code" not in seen and not seen["can_manage"]

    def test_only_analysts_create_groups_and_assign(self, campers):
        for who in (CAMPER, MEMBER):
            with pytest.raises(HTTPException):
                run(bc.require_editor(who))

    def test_assigning_moves_people_between_groups(self, campers):
        g1, g2 = self._group("Group 1"), self._group("Group 2")
        run(bc.assign_member(g1, bc.AssignIn(uid="bc1"), ANALYST))
        run(bc.assign_member(g1, bc.AssignIn(uid="bc2"), ANALYST))
        assert self._members(ANALYST, g1) == ["bc1", "bc2"]
        run(bc.assign_member(g2, bc.AssignIn(uid="bc2"), ANALYST))          # moved, not copied
        assert self._members(ANALYST, g1) == ["bc1"] and self._members(ANALYST, g2) == ["bc2"]
        assert [u["uid"] for u in _projects(ANALYST)["undecided"]] == ["bc3"]
        with pytest.raises(HTTPException) as exc:
            run(bc.assign_member(g1, bc.AssignIn(uid="gm1"), ANALYST))       # not in the Bootcamp
        assert "isn't in the Bootcamp" in exc.value.detail

    def test_moving_someone_out_of_a_member_project_keeps_or_clears_it(self, campers):
        own = _start()["id"]                                  # Amy's own project, just her
        g1 = self._group()
        run(bc.assign_member(g1, bc.AssignIn(uid="bc1"), ANALYST))
        assert all(p["id"] != own for p in _projects(ANALYST)["projects"])   # emptied, so it went

    def test_assigning_withdraws_their_requests(self, campers):
        own = _start()["id"]
        run(bc.request_to_join(own, BEN))
        g1 = self._group()
        run(bc.assign_member(g1, bc.AssignIn(uid="bc2"), ANALYST))
        assert _mine(CAMPER)["requests"] == []

    def test_removing_and_an_empty_analyst_group_stays(self, campers):
        g1 = self._group()
        run(bc.assign_member(g1, bc.AssignIn(uid="bc1"), ANALYST))
        out = run(bc.unassign_member(g1, "bc1", ANALYST))
        assert out["removed"] is False and self._members(ANALYST, g1) == []
        run(bc.assign_member(g1, bc.AssignIn(uid="bc1"), ANALYST))
        assert run(bc.leave_project(g1, CAMPER))["removed"] is False      # leaving it doesn't delete it either

    def test_making_a_lead_hands_them_the_group(self, campers):
        g1 = self._group()
        run(bc.assign_member(g1, bc.AssignIn(uid="bc1"), ANALYST))
        run(bc.assign_member(g1, bc.AssignIn(uid="bc2"), ANALYST))
        run(bc.make_lead(g1, bc.AssignIn(uid="bc2"), ANALYST))
        p = _mine(BEN)
        assert p["is_owner"] and p["code"]
        run(bc.update_project(g1, bc.ProjectIn(name="Renamed by Ben"), BEN))
        with pytest.raises(HTTPException):
            run(bc.make_lead(g1, bc.AssignIn(uid="bc3"), ANALYST))        # not in the group

    def test_analysts_can_run_any_group(self, campers):
        own = _start()["id"]
        run(bc.request_to_join(own, BEN))
        run(bc.decide_request(own, "bc2", bc.RequestDecision(accept=True), ANALYST))
        run(bc.update_project(own, bc.ProjectIn(name="Renamed by an Analyst"), ANALYST))
        run(bc.new_code(own, ANALYST))
        p = _mine(CAMPER)
        assert p["name"] == "Renamed by an Analyst" and [m["uid"] for m in p["members"]] == ["bc1", "bc2"]
        with pytest.raises(HTTPException):
            run(bc.update_project(own, bc.ProjectIn(name="Not mine"), BEN))   # an ordinary member still can't


# ── Week 7 group check-ins ──────────────────────────────────────────────────

SUN_9 = "2026-11-22T09:00:00Z"          # 9am London (GMT in November)
SUN_930 = "2026-11-22T09:30:00Z"


@pytest.fixture
def week7(campers, monkeypatch):
    sent, events, deleted = [], [], []

    async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None, **_):
        sent.append({"to": to, "cc": cc, "subject": subject, "body": body_html, "ics": ics})
        return True

    async def fake_event(**kw):
        events.append(kw)
        return {"event_id": f"ev{len(events)}", "meet_link": "https://meet.google.com/abc", "ical_uid": f"uid{len(events)}",
                "organizer_email": "admin@alphabook.uk", "sequence": 0}

    async def fake_delete(event_id):
        deleted.append(event_id)
        return True
    monkeypatch.setattr(bc.mailer, "send_email", fake_send)
    monkeypatch.setattr(bc.gcal, "create_meet_event", fake_event)
    monkeypatch.setattr(bc.gcal, "delete_event", fake_delete)
    campers.collections["users"]["an1"]["email"] = "warren@ox.ac.uk"
    campers.collections["users"]["bc1"]["email"] = "amy@gmail.com"
    bc._analysts_cache.clear()
    gid = run(bc.create_group(bc.ProjectIn(name="Group 1"), ANALYST))["id"]
    for uid in ("bc1", "bc2"):
        run(bc.assign_member(gid, bc.AssignIn(uid=uid), ANALYST))
    return {"gid": gid, "sent": sent, "events": events, "deleted": deleted}


def _w7(viewer, gid):
    return next(p for p in _projects(viewer)["projects"] if p["id"] == gid).get("week7")


class TestWeek7:
    def test_slots_must_be_week_7_half_hours_in_the_day(self):
        assert bc.checkin_slot(SUN_9).hour == 9
        for bad in ("2026-11-21T09:00:00Z", "2026-11-29T09:00:00Z", "2026-11-22T09:15:00Z",
                    "2026-11-22T06:30:00Z", "2026-11-22T19:00:00Z", "2026-11-22T09:00:00"):
            with pytest.raises(ValueError):
                bc.checkin_slot(bad)

    def test_members_mark_their_own_times_and_see_the_group_overlap(self, week7):
        gid = week7["gid"]
        run(bc.set_availability(gid, bc.AvailabilityIn(slots=[SUN_9, SUN_930]), CAMPER))
        run(bc.set_availability(gid, bc.AvailabilityIn(slots=[SUN_9]), BEN))
        mine = _w7(CAMPER, gid)
        assert mine["mine"] == [SUN_9, SUN_930]
        assert mine["availability"]["who"][SUN_9] == ["Amy", "Ben Ng"] and mine["availability"]["missing"] == []
        assert "notes" not in mine                                          # members never see the notes

    def test_only_the_groups_own_members_can_mark(self, week7):
        with pytest.raises(HTTPException) as exc:
            run(bc.set_availability(week7["gid"], bc.AvailabilityIn(slots=[SUN_9]), CY))
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException):
            run(bc.set_availability(week7["gid"], bc.AvailabilityIn(slots=["2026-11-30T09:00:00Z"]), CAMPER))

    def test_others_dont_see_a_groups_week_7(self, week7):
        assert _w7(CY, week7["gid"]) is None

    def test_booking_invites_the_whole_group_and_the_analyst(self, week7):
        gid = week7["gid"]
        out = run(bc.book_checkin(gid, bc.CheckinIn(when=SUN_9, analyst_id="an1", message="Bring your plan"), ANALYST))
        assert out["emailed"] and out["checkin"]["analyst_name"] == "Warren Jin"
        ev = week7["events"][-1]
        assert set(ev["attendee_emails"]) >= {"amy@ox.ac.uk", "ben@ox.ac.uk", "warren@ox.ac.uk"}
        assert (ev["end"] - ev["start"]).total_seconds() == 30 * 60
        mail = week7["sent"][-1]
        assert "amy@ox.ac.uk" in mail["to"] and "ben@ox.ac.uk" in mail["to"] and mail["cc"] == "warren@ox.ac.uk"
        assert b"BEGIN:VCALENDAR" in mail["ics"] and "Bring your plan" in mail["body"]
        booked = _w7(BEN, gid)["booked"]
        assert booked["meet_link"] == "https://meet.google.com/abc" and booked["when"] == SUN_9

    def test_moving_replaces_the_old_event(self, week7):
        gid = week7["gid"]
        run(bc.book_checkin(gid, bc.CheckinIn(when=SUN_9, analyst_id="an1"), ANALYST))
        run(bc.book_checkin(gid, bc.CheckinIn(when=SUN_930, analyst_id="an1"), ANALYST))
        assert week7["deleted"] == ["ev1"] and "moved to" in week7["sent"][-1]["subject"]

    def test_cancelling_tells_the_group(self, week7):
        gid = week7["gid"]
        run(bc.book_checkin(gid, bc.CheckinIn(when=SUN_9, analyst_id="an1"), ANALYST))
        run(bc.cancel_checkin(gid, ANALYST))
        assert _w7(CAMPER, gid)["booked"] is None and "cancelled" in week7["sent"][-1]["subject"]

    def test_only_analysts_book_and_a_real_analyst_takes_it(self, week7):
        with pytest.raises(HTTPException):
            run(bc.require_editor(CAMPER))
        with pytest.raises(HTTPException) as exc:
            run(bc.book_checkin(week7["gid"], bc.CheckinIn(when=SUN_9, analyst_id="bc1"), ANALYST))
        assert "Analyst" in exc.value.detail

    def test_notes_are_shared_between_analysts_and_hidden_from_members(self, week7, campers):
        gid = week7["gid"]
        run(bc.add_note(gid, bc.NoteIn(text="Strong on data, weak on the write-up"), ANALYST))
        campers.collections["users"]["an2"] = {"username": "hao", "full_name": "Hao", "membership": mb.M_QUANT_ANALYST,
                                               "email": "hao@ox.ac.uk"}
        hao = User(id="an2", username="hao")
        notes = _w7(hao, gid)["notes"]
        assert [n["text"] for n in notes] == ["Strong on data, weak on the write-up"] and notes[0]["by_name"] == "Warren Jin"
        assert "notes" not in _w7(CAMPER, gid)
        with pytest.raises(HTTPException):
            run(bc.delete_note(gid, notes[0]["id"], hao))                  # only its author
        run(bc.delete_note(gid, notes[0]["id"], ANALYST))
        assert _w7(hao, gid)["notes"] == []

    def test_emailing_the_group_is_one_email_with_the_sender_copied(self, week7, campers):
        gid = week7["gid"]
        campers.collections["users"]["an2"] = {"username": "hao", "full_name": "Hao Li", "membership": mb.M_QUANT_ANALYST,
                                               "email": "hao@ox.ac.uk"}
        bc._analysts_cache.clear()
        hao = User(id="an2", username="hao", email="hao@ox.ac.uk")
        out = run(bc.message_group(gid, bc.GroupMessageIn(body="Room 2 at 3pm?\n\nReply all."), hao))
        mail = week7["sent"][-1]
        assert len(week7["sent"]) == 1                                      # one email, not one each
        assert "amy@ox.ac.uk" in mail["to"] and "ben@ox.ac.uk" in mail["to"]
        assert mail["cc"] == "hao@ox.ac.uk"                                 # only the Analyst who wrote it
        assert "Room 2 at 3pm?" in mail["body"] and mail["subject"] == "Bootcamp group: Group 1"
        assert out["sent_to"] == ["Amy", "Ben Ng"]
        log = _w7(ANALYST, gid)["messages"]                                 # every Analyst sees it went
        assert [m["by_name"] for m in log] == ["Hao Li"] and "messages" not in _w7(CAMPER, gid)

    def test_emailing_only_the_members_ticked(self, week7):
        gid = week7["gid"]
        run(bc.add_note(gid, bc.NoteIn(text="keep me"), ANALYST))
        run(bc.message_group(gid, bc.GroupMessageIn(subject="Just you", body="Hi", members=["bc2", "outsider"]), ANALYST))
        mail = week7["sent"][-1]
        assert "ben@ox.ac.uk" in mail["to"] and "amy" not in mail["to"] and mail["subject"] == "Just you"
        assert [n["text"] for n in _w7(ANALYST, gid)["notes"]] == ["keep me"]   # the log doesn't wipe the notes
        for bad in (bc.GroupMessageIn(body="  "), bc.GroupMessageIn(body="Hi", members=["outsider"])):
            with pytest.raises(HTTPException):
                run(bc.message_group(gid, bad, ANALYST))
        with pytest.raises(HTTPException):
            run(bc.require_editor(CAMPER))

    def test_analysts_get_the_list_of_analysts_without_a_scan(self, week7, campers):
        out = _projects(ANALYST)
        assert [a["name"] for a in out["analysts"]] == ["Warren Jin"]
        assert not {c.name for c in campers.scans} & {"users", "applications"}
        assert _projects(CAMPER)["analysts"] == []


# ── Group submissions ───────────────────────────────────────────────────────

@pytest.fixture
def group(campers):
    gid = run(bc.create_group(bc.ProjectIn(name="Group 1"), ANALYST))["id"]
    for uid in ("bc1", "bc2"):
        run(bc.assign_member(gid, bc.AssignIn(uid=uid), ANALYST))
    return gid


def _sub(user, gid):
    return next(p for p in _projects(user)["projects"] if p["id"] == gid).get("submission")


class TestSubmissions:
    def test_any_member_adds_and_removes_any_file_and_analysts_see_it(self, group, campers):
        run(bc.add_submission_file(group, _upload("report.pdf"), CAMPER))
        out = run(bc.add_submission_file(group, _upload("model.ipynb", b"{}", "application/json"), BEN))["submission"]
        assert [f["name"] for f in out["files"]] == ["report.pdf", "model.ipynb"]
        assert out["files"][0]["by_name"] == "Amy" and out["updated_by_name"] == "Ben Ng"
        assert all(path.startswith(f"bootcamp/projects/{group}/") for path in campers.bucket.blobs)
        seen = _sub(ANALYST, group)                                          # Analysts see it, can't change it
        assert len(seen["files"]) == 2 and seen["can_edit"] is False and _sub(BEN, group)["can_edit"] is True
        amys = out["files"][0]["id"]
        run(bc.remove_submission_file(group, amys, BEN))                     # Ben takes off Amy's file
        assert [f["name"] for f in _sub(CAMPER, group)["files"]] == ["model.ipynb"] and len(campers.bucket.blobs) == 1

    def test_nobody_else_sees_or_changes_it(self, group):
        f = run(bc.add_submission_file(group, _upload("report.pdf"), CAMPER))["submission"]["files"][0]
        assert _sub(CY, group) is None                                       # another camper: not even the section
        for call in (lambda: run(bc.add_submission_file(group, _upload("x.pdf"), CY)),
                     lambda: run(bc.remove_submission_file(group, f["id"], CY)),
                     lambda: run(bc.set_submission_note(group, bc.SubmissionNoteIn(note="hi"), CY)),
                     lambda: run(bc.download_submission_file(group, f["id"], user=CY)),
                     lambda: run(bc.view_submission_file(group, f["id"], CY)),
                     lambda: run(bc.add_submission_file(group, _upload("x.pdf"), ANALYST)),
                     lambda: run(bc.remove_submission_file(group, f["id"], ANALYST))):
            with pytest.raises(HTTPException) as exc:
                call()
            assert exc.value.status_code == 403
        assert _body(run(bc.download_submission_file(group, f["id"], user=ANALYST))) == b"%PDF-1.4 slides"
        assert _body(run(bc.download_submission_file(group, f["id"], user=BEN))) == b"%PDF-1.4 slides"

    def test_the_note_and_the_rules_on_files(self, group):
        run(bc.set_submission_note(group, bc.SubmissionNoteIn(note="  Start with report.pdf  "), BEN))
        assert _sub(ANALYST, group)["note"] == "Start with report.pdf"
        with pytest.raises(HTTPException):
            run(bc.add_submission_file(group, _upload("virus.exe", b"MZ"), CAMPER))
        with pytest.raises(HTTPException):
            run(bc.add_submission_file(group, _upload("empty.pdf", b""), CAMPER))

    def test_slides_open_in_the_office_viewer_for_analysts(self, group):
        from urllib.parse import parse_qs, unquote, urlparse
        pptx = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        f = run(bc.add_submission_file(group, _upload("Final.pptx", b"PK deck", pptx), CAMPER))["submission"]["files"][0]
        loc = run(bc.view_submission_file(group, f["id"], ANALYST)).headers["location"]
        src = parse_qs(urlparse(loc).query)["src"][0]
        token = src.split("/shared/")[1].split("/")[0]
        assert _body(run(bc.shared_file(token, unquote(src.rsplit("/", 1)[1])))) == b"PK deck"

    def test_files_go_when_the_group_does(self, group, campers):
        run(bc.add_submission_file(group, _upload("report.pdf"), CAMPER))
        run(bc.remove_project(group, ANALYST))
        assert campers.bucket.blobs == {}

    def test_files_go_when_the_last_member_leaves_a_members_project(self, campers):
        pid = _start()["id"]
        run(bc.add_submission_file(pid, _upload("report.pdf"), CAMPER))
        assert run(bc.leave_project(pid, CAMPER))["removed"] and campers.bucket.blobs == {}


# ── Mini-project presentation slots ─────────────────────────────────────────

class TestPresentations:
    def test_the_slots(self):
        slots = bc.presentation_slots()
        assert len(slots) == 18 and slots[0]["key"] == "2026-12-02T17:00" and slots[-1]["time"] == "19:40–20:00"
        assert {s["venue"] for s in slots[:9]} == {"Exeter College"} and {s["venue"] for s in slots[9:]} == {"Harris Manchester College"}

    def test_any_member_books_moves_and_frees_one_slot(self, group):
        run(bc.book_presentation(group, bc.PresentationIn(slot="2026-12-02T17:00"), CAMPER))
        run(bc.book_presentation(group, bc.PresentationIn(slot="2026-12-03T18:20"), BEN))     # moves, still one
        mine = next(p for p in _projects(CAMPER)["projects"] if p["id"] == group)
        assert mine["presentation"] == "2026-12-03T18:20"
        sched = _projects(CY)["presentations"]                               # everyone sees what's taken
        taken = [s for s in sched["slots"] if s.get("taken")]
        assert [s["key"] for s in taken] == ["2026-12-03T18:20"] and taken[0]["taken"]["group_name"] == "Group 1"
        run(bc.cancel_presentation(group, CAMPER))
        assert not any(s.get("taken") for s in _projects(CY)["presentations"]["slots"])

    def test_one_group_per_slot_and_only_members_or_analysts(self, group, campers):
        other = run(bc.create_group(bc.ProjectIn(name="Group 2"), ANALYST))["id"]
        run(bc.assign_member(other, bc.AssignIn(uid="bc3"), ANALYST))
        run(bc.book_presentation(group, bc.PresentationIn(slot="2026-12-02T17:20"), CAMPER))
        with pytest.raises(HTTPException) as exc:
            run(bc.book_presentation(other, bc.PresentationIn(slot="2026-12-02T17:20"), CY))
        assert exc.value.status_code == 409
        with pytest.raises(HTTPException) as exc:
            run(bc.book_presentation(group, bc.PresentationIn(slot="2026-12-02T17:40"), CY))   # not her group
        assert exc.value.status_code == 403
        with pytest.raises(HTTPException):
            run(bc.book_presentation(group, bc.PresentationIn(slot="2026-12-02T16:40"), CAMPER))  # not a slot
        run(bc.book_presentation(other, bc.PresentationIn(slot="2026-12-02T17:40"), ANALYST))     # Analysts can
        run(bc.cancel_presentation(group, ANALYST))
        sched = _projects(ANALYST)["presentations"]
        assert sched["booked"] == 1 and sched["unbooked"] == ["Group 1"]


# ── Judging ─────────────────────────────────────────────────────────────────

ANALYST2 = User(id="an2", username="sara")


@pytest.fixture
def judges(group, campers):
    campers.collections["users"]["an2"] = {"username": "sara", "full_name": "Sara Bo", "membership": mb.M_QUANT_ANALYST}
    bc._profile_cache.clear()
    return group


def _score(user, gid, a=2, b=2, c=1, d=0.5, p=0, individual=None, overall=None, comment=""):
    return run(bc.score_project(gid, bc.ScoreIn(a=a, b=b, c=c, d=d, p=p, individual=individual or {},
                                                overall=overall or {}, comment=comment), user))


class TestJudging:
    def test_attendance_percent_shows_in_the_ranking(self):
        registers = {"s1": {"u1": "present", "u2": "absent"}, "s2": {"u1": "late", "u2": "excused"}, "s3": {}}
        att = bc.attendance_percents(registers)
        assert att == {"u1": 90, "u2": 0}
        roster = {"u1": {"name": "A", "email": ""}, "u2": {"name": "B", "email": ""}, "u3": {"name": "C", "email": ""}}
        rows = {r["uid"]: r for r in bc.judging_table({}, [], roster, {}, att)["ranking"]}
        assert (rows["u1"]["attendance"], rows["u2"]["attendance"], rows["u3"]["attendance"]) == (90, 0, None)

    def test_final_score_weights_pitch_attendance_and_extra_credit(self):
        ivan = "tB95jV4gTBefIDC3Zod2SRYVkmX2"
        assert bc.final_score(15, 100, "x") == 95                     # 85 + 10, no extra credit
        assert bc.final_score(15, 100, ivan) == 100
        assert bc.final_score(7.5, 50, "x") == 47.5                   # 42.5 + 5
        assert bc.final_score(12, None, "x") == 68                    # no attendance marked counts as 0
        assert bc.final_score(None, 100, ivan) is None                # no pitch score: unranked
        assert set(bc.EXTRA_CREDIT.values()) == {"Ivan Bakhturin", "Fraser de Rivaz"}

    def _convert(self, uid, membership=mb.M_QUANT_ANALYST):
        db_module.db.collections["users"][uid]["membership"] = membership
        bc._bootcamp_cache.clear()
        bc._profile_cache.clear()

    def test_someone_made_an_analyst_stays_in_the_judging_as_converted(self, judges):
        _score(ANALYST, judges, individual={"bc1": 1.5})
        run(bc.set_decision("bc1", bc.DecisionIn(decision="accept"), ANALYST))
        before = {r["uid"]: r for r in run(bc.judging(ANALYST))["ranking"]}
        self._convert("bc1")
        out = run(bc.judging(ANALYST))
        after = {r["uid"]: r for r in out["ranking"]}
        assert set(after) == set(before)
        assert after["bc1"] == {**before["bc1"], "converted": True}                  # same name, score, rank, flag
        assert not after["bc2"]["converted"]
        assert out["counts"]["accept"] == 0                                          # counted as converted instead
        members = {m["uid"]: m for g in out["groups"] for m in g["members"]}
        assert members["bc1"]["name"] == before["bc1"]["name"] and members["bc1"]["converted"]
        assert "bc1" not in run(bc._bootcamp())                                      # Bootcamp-wide emails leave them out

    def test_bootcamp_members_arent_told_who_converted(self, judges):
        name = run(bc._roster())["bc1"]["name"]
        self._convert("bc1")
        seen = run(bc.list_projects(User(id="bc2", username="ben")))
        rows = [m for p in seen["projects"] for m in p["members"]]
        assert name in [m["name"] for m in rows] and all("converted" not in m for m in rows + seen["undecided"])

    def test_leaving_without_converting_drops_out_of_the_ranking(self, judges):
        self._convert("bc1", mb.M_MEMBER)
        out = run(bc.judging(ANALYST))
        assert "bc1" not in [r["uid"] for r in out["ranking"]]
        assert all("no longer" not in m["name"] for g in out["groups"] for m in g["members"])

    def test_the_ranking_is_by_final_score(self):
        roster = {"u1": {"name": "A", "email": ""}, "u2": {"name": "B", "email": ""}}
        projects = {"g": {"name": "G", "members": ["u1", "u2"]}}
        sheet = {"project_id": "g", "analyst_id": "an", "overall": {"u1": 10, "u2": 9.5}}
        rows = bc.judging_table(projects, [sheet], roster, {}, {"u1": 20, "u2": 100})["ranking"]
        # u1: 85*10/15 + 2 = 58.7; u2: 85*9.5/15 + 10 = 63.8, so the better attender ranks first
        assert [(r["uid"], r["final"], r["rank"]) for r in rows] == [("u2", 63.8, 1), ("u1", 58.7, 2)]

    def test_the_formula(self):
        assert bc.team_score({"a": 3, "b": 3, "c": 2, "d": 1, "p": 2}) == 13      # A + B × (1 + D) + C + P
        assert bc.team_score({"a": 2, "b": 2, "c": 1, "d": 0.5, "p": 0}) == 6
        assert bc.team_score({"a": 2, "b": 2, "c": 1, "d": 0.5, "p": 1.5}) == 7.5
        assert bc.max_individual() == 15 == bc.OVERALL_MAX

    def test_one_analyst_scores_a_group_and_its_members(self, judges):
        out = _score(ANALYST, judges, individual={"bc1": 1.5})
        assert out["team"] == 6 and out["individual"] == {"bc1": 7.5, "bc2": 6}   # no bonus given means 0
        ranking = run(bc.judging(ANALYST))["ranking"]
        top = {r["uid"]: r for r in ranking}
        assert top["bc1"]["score"] == 7.5 and top["bc1"]["rank"] == 1 and top["bc2"]["rank"] == 2
        assert top["bc3"]["score"] is None and top["bc3"]["rank"] is None          # not in a group: unranked

    def test_scores_from_several_analysts_are_averaged_and_one_each(self, judges):
        _score(ANALYST, judges, a=3, b=3, c=2, d=1, individual={"bc1": 2})        # team 11 (P 0), bc1 13
        _score(ANALYST2, judges, a=1, b=1, c=0, d=0.25, individual={"bc1": 0})    # team 2.25, bc1 2.25
        _score(ANALYST2, judges, a=1, b=1, c=0, d=0.25, individual={"bc1": 0})    # saving again replaces, not adds
        out = run(bc.judging(ANALYST))
        g = next(x for x in out["groups"] if x["id"] == judges)
        assert g["team"] == round((11 + 2.25) / 2, 2)
        assert "judges" not in g and "judge_names" not in g                         # who judged isn't shown
        bc1 = next(r for r in out["ranking"] if r["uid"] == "bc1")
        assert bc1["score"] == round((13 + 2.25) / 2, 2)
        assert g["mine"]["a"] == 3                                                   # your own sheet comes back

    def test_analysts_see_each_others_notes_without_names(self, judges):
        _score(ANALYST, judges, comment="Great Q&A")
        _score(ANALYST2, judges, comment="  Slides were rushed  ")
        mine = next(x for x in run(bc.judging(ANALYST))["groups"] if x["id"] == judges)
        assert mine["notes"] == ["Slides were rushed"] and mine["mine"]["comment"] == "Great Q&A"
        theirs = next(x for x in run(bc.judging(ANALYST2))["groups"] if x["id"] == judges)
        assert theirs["notes"] == ["Great Q&A"]
        _score(ANALYST2, judges, comment="")                                         # an empty note isn't listed
        assert next(x for x in run(bc.judging(ANALYST))["groups"] if x["id"] == judges)["notes"] == []

    def test_withdrawing_takes_your_scores_out(self, judges):
        _score(ANALYST, judges)
        run(bc.withdraw_score(judges, ANALYST))
        out = run(bc.judging(ANALYST))
        g = next(x for x in out["groups"] if x["id"] == judges)
        assert g["mine"] is None and g["team"] is None
        assert next(r for r in out["ranking"] if r["uid"] == "bc1")["score"] is None

    def test_only_the_rubric_values_are_accepted(self, judges):
        for bad in ({"a": 4}, {"b": 0}, {"c": 3}, {"d": 0.75}, {"p": 2.5}):
            with pytest.raises(HTTPException) as exc:
                _score(ANALYST, judges, **bad)
            assert exc.value.status_code == 400
        with pytest.raises(HTTPException):
            _score(ANALYST, judges, individual={"bc1": 3})

    def test_bonuses_for_people_outside_the_group_are_ignored(self, judges):
        out = _score(ANALYST, judges, individual={"bc3": 2})
        assert set(out["individual"]) == {"bc1", "bc2"}

    def test_members_cannot_see_or_score(self, judges):
        import inspect
        assert inspect.signature(bc.judging).parameters["user"].default.dependency is bc.require_judging_reader
        for endpoint in (bc.score_project, bc.withdraw_score, bc.score_member, bc.set_decision):
            assert inspect.signature(endpoint).parameters["user"].default.dependency is bc.require_judge
        with pytest.raises(HTTPException) as exc:
            run(bc.require_judge(CAMPER))
        assert exc.value.status_code == 403

    def test_locked_judging_can_be_seen_but_not_changed(self, judges, monkeypatch):
        _score(ANALYST, judges)
        monkeypatch.setattr(bc, "JUDGING_OPEN", False)
        for who in (ANALYST, ADMIN):                                  # nobody can change it, admins included
            with pytest.raises(HTTPException) as exc:
                run(bc.require_judge(who))
            assert exc.value.status_code == 403
        out = run(bc.judging(ANALYST))                                # but every Analyst can still look
        assert out["locked"] is True and any(g["id"] == judges for g in out["groups"])
        posts = run(bc.list_posts(ANALYST))
        assert posts["can_judge"] is True and posts["judging_locked"] is True
        with pytest.raises(HTTPException):
            run(bc.require_judging_reader(CAMPER))                    # members still can't
        monkeypatch.setattr(bc, "JUDGING_OPEN", True)
        assert run(bc.require_judge(ANALYST)) is ANALYST
        assert run(bc.judging(ANALYST))["locked"] is False
        assert run(bc.list_posts(ANALYST))["judging_locked"] is False

    def test_accept_and_reject_are_flags_that_can_change(self, judges):
        run(bc.set_decision("bc1", bc.DecisionIn(decision="accept"), ANALYST))
        run(bc.set_decision("bc2", bc.DecisionIn(decision="reject"), ANALYST2))
        out = run(bc.judging(ANALYST))
        flags = {r["uid"]: (r["decision"], r["decided_by"]) for r in out["ranking"]}
        assert flags["bc1"] == ("accept", "Warren Jin") and flags["bc2"] == ("reject", "Sara Bo")
        assert out["counts"] == {"accept": 1, "reject": 1}
        run(bc.set_decision("bc1", bc.DecisionIn(decision="reject"), ANALYST2))   # changed
        run(bc.set_decision("bc2", bc.DecisionIn(decision=None), ANALYST))        # cleared
        rows = {r["uid"]: r for r in run(bc.judging(ANALYST))["ranking"]}
        assert rows["bc1"]["decision"] == "reject" and rows["bc2"]["decision"] is None
        assert rows["bc2"]["decided_by"] == "" and rows["bc2"]["decided_at"] is None
        assert run(bc.judging(ANALYST))["counts"] == {"accept": 0, "reject": 1}
        history = db_module.db.collections[bc.DECISIONS]["bc1"]["history"]       # who changed what is kept
        assert [(h["decision"], h["by_name"]) for h in history] == [("accept", "Warren Jin"), ("reject", "Sara Bo")]
        assert [h["decision"] for h in db_module.db.collections[bc.DECISIONS]["bc2"]["history"]] == ["reject", None]
        assert db_module.db.collections["users"]["bc1"]["membership"] == mb.M_QUANT_BOOTCAMP   # nothing else happens
        with pytest.raises(HTTPException):
            run(bc.set_decision("bc1", bc.DecisionIn(decision="maybe"), ANALYST))
        with pytest.raises(HTTPException) as exc:
            run(bc.set_decision("nobody", bc.DecisionIn(decision="accept"), ANALYST))
        assert exc.value.status_code == 404

    def test_ties_share_a_rank(self, judges):
        _score(ANALYST, judges)                                                       # both members on 6
        ranks = {r["uid"]: r["rank"] for r in run(bc.judging(ANALYST))["ranking"]}
        assert ranks["bc1"] == ranks["bc2"] == 1

    def test_an_overall_score_replaces_the_rubric_for_that_member(self, judges):
        out = _score(ANALYST, judges, individual={"bc1": 2}, overall={"bc1": 12.5})   # rubric team 6
        assert out["individual"] == {"bc1": 12.5, "bc2": 6}
        _score(ANALYST2, judges, a=None, b=None, c=None, d=None, p=None, overall={"bc1": 3})  # overall only
        rows = {r["uid"]: r for r in run(bc.judging(ANALYST))["ranking"]}
        assert rows["bc1"]["score"] == round((12.5 + 3) / 2, 2)
        assert rows["bc2"]["score"] == 6                       # the second sheet gave bc2 nothing, so it doesn't count
        assert rows["bc1"]["team"] == 6                         # team average only from sheets with the rubric
        mine = next(g for g in run(bc.judging(ANALYST2))["groups"] if g["id"] == judges)["mine"]
        assert mine["overall"] == {"bc1": 3} and mine["a"] is None

    def test_an_overall_score_can_go_up_to_15(self, judges):
        assert _score(ANALYST, judges, overall={"bc1": 15})["individual"]["bc1"] == 15
        assert run(bc.judging(ANALYST))["max_overall"] == 15

    def test_a_sheet_needs_the_whole_rubric_or_an_overall_score(self, judges):
        for bad in ({"a": None, "b": None, "c": None, "d": None, "p": None},         # nothing at all
                    {"p": None},                                                     # rubric half done
                    {"overall": {"bc1": 15.5}},                                      # over the maximum
                    {"overall": {"bc1": -1}}):
            with pytest.raises(HTTPException) as exc:
                _score(ANALYST, judges, **bad)
            assert exc.value.status_code == 400

    def test_a_score_typed_in_the_ranking_goes_on_your_sheet(self, judges):
        out = run(bc.score_member("bc1", bc.OverallIn(overall=14), ANALYST))      # no sheet yet: one is made
        assert out["score"] == 14
        rows = {r["uid"]: r for r in run(bc.judging(ANALYST))["ranking"]}
        assert rows["bc1"]["score"] == 14 and rows["bc1"]["my_overall"] == 14
        assert rows["bc2"]["score"] is None                                      # nobody else got anything
        _score(ANALYST, judges, overall={"bc1": 14})                               # the form keeps it as well
        run(bc.score_member("bc2", bc.OverallIn(overall=9.5), ANALYST))
        sheet = db_module.db.collections[bc.SCORES][f"{judges}__an1"]
        assert sheet["overall"] == {"bc1": 14, "bc2": 9.5} and sheet["a"] == 2      # rubric left alone
        run(bc.score_member("bc1", bc.OverallIn(overall=None), ANALYST))          # cleared: back to the rubric
        rows = {r["uid"]: r for r in run(bc.judging(ANALYST))["ranking"]}
        assert rows["bc1"]["score"] == 6 and rows["bc1"]["my_overall"] is None

    def test_clearing_the_last_ranking_score_removes_an_empty_sheet(self, judges):
        run(bc.score_member("bc1", bc.OverallIn(overall=8), ANALYST))
        run(bc.score_member("bc1", bc.OverallIn(overall=None), ANALYST))
        assert f"{judges}__an1" not in db_module.db.collections[bc.SCORES]

    def test_ranking_scores_are_checked(self, judges):
        with pytest.raises(HTTPException):
            run(bc.score_member("bc1", bc.OverallIn(overall=15.5), ANALYST))
        with pytest.raises(HTTPException) as exc:
            run(bc.score_member("bc3", bc.OverallIn(overall=10), ANALYST))      # not in a group
        assert exc.value.status_code == 400
        import inspect
        assert inspect.signature(bc.score_member).parameters["user"].default.dependency is bc.require_judge

    def test_a_withdrawn_sheet_is_kept_aside_not_lost(self, judges):
        _score(ANALYST, judges, comment="strong Q&A")
        run(bc.withdraw_score(judges, ANALYST))
        kept = list(db_module.db.collections[bc.WITHDRAWN].values())
        assert len(kept) == 1 and kept[0]["comment"] == "strong Q&A" and kept[0]["withdrawn_at"]
        assert f"{judges}__an1" not in db_module.db.collections[bc.SCORES]

    def test_many_quick_scores_at_once_are_all_kept(self, judges, campers, monkeypatch):
        async def slow_get(self):                     # like Firestore: the read is taken, then the answer
            data = dict(self._store[self.id]) if self.id in self._store else None    # takes a while to arrive
            await asyncio.sleep(0)
            return type("Snap", (), {"id": self.id, "exists": data is not None,
                                     "to_dict": lambda _s: dict(data) if data is not None else None})()
        monkeypatch.setattr(_Ref, "get", slow_get)
        for i in range(4, 12):                                                   # a bigger group
            campers.collections["users"][f"bc{i}"] = {"username": f"m{i}", "full_name": f"M {i}",
                                                       "membership": mb.M_QUANT_BOOTCAMP}
        bc._bootcamp_cache.clear()
        for i in range(4, 12):
            run(bc.assign_member(judges, bc.AssignIn(uid=f"bc{i}"), ANALYST))

        async def burst():
            await asyncio.gather(*(bc.score_member(f"bc{i}", bc.OverallIn(overall=i), ANALYST) for i in range(4, 12)))
        run(burst())
        sheet = db_module.db.collections[bc.SCORES][f"{judges}__an1"]
        assert sheet["overall"] == {f"bc{i}": i for i in range(4, 12)}               # none lost to another save
