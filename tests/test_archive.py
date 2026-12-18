"""app/archive.py: a finished cycle moved to an admins-only archive."""

import asyncio
import datetime as dt

import pytest
from fastapi import HTTPException

from app import applications as ap
from app import archive
from app import bootcamp as bc
from app import db as db_module
from app.models import User
from tests.fakefs import FakeFirestore

ADMIN = User(id="adm", username="admin", is_admin=True)
ANALYST = User(id="an1", username="warren")
T = dt.datetime(2026, 10, 1, 12, tzinfo=dt.timezone.utc)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def fs(monkeypatch):
    fake = FakeFirestore()
    monkeypatch.setattr(db_module, "db", fake, raising=False)
    bc._bootcamp_cache.clear()
    bc._profile_cache.clear()
    for uid, name, m in (("adm", "Admin", "Quant Analyst"), ("an1", "Warren Jin", "Quant Analyst"),
                         ("bc1", "Amy Li", "Quant Analyst"), ("bc2", "Ben Ng", "Quant Bootcamp"),
                         ("x9", "Cat Roe", "General public")):
        fake.put(f"users/{uid}", {"username": uid, "full_name": name, "email": f"{uid}@ox.ac.uk", "membership": m})
    review = {"reviewer_name": "warren", "cv_rubric": {}, "cv_score": None, "note": "Strong maths", "updated_at": T}
    for uid, status, prog in (("bc1", "accepted", "Quant Bootcamp"), ("bc2", "accepted", "Quant Bootcamp"),
                              ("x9", "rejected", "Quant Analyst")):
        fake.put(f"applications/{uid}", {"user_id": uid, "username": uid, "full_name": "", "status": status,
                                          "programme": prog, "submitted_at": T, "decided_by": "warren",
                                          "decided_at": T, "reviews": {"an1": review}, "oa": {}})
    fake.put("bootcamp_projects/g1", {"name": "Group One", "members": ["bc1", "bc2"], "owner": "bc1"})
    fake.put("bootcamp_scores/g1_an1", {"project_id": "g1", "analyst_id": "an1", "analyst_name": "Warren Jin",
                                        "a": 3, "b": 2, "c": 1, "d": 0.5, "p": 1, "individual": {"bc1": 2},
                                        "overall": {}, "comment": "Great Q&A", "updated_at": T})
    fake.put("bootcamp_scores_withdrawn/old", {"project_id": "g1", "analyst_id": "an2", "comment": "", "withdrawn_at": T})
    fake.put("bootcamp_decisions/bc1", {"decision": "accept", "by_name": "Warren Jin", "history": []})
    fake.put("bootcamp_decisions/bc2", {"decision": "reject", "by_name": "Warren Jin", "history": []})
    fake.put(f"bootcamp_attendance/{bc._session_ids()[0]}", {"marks": {"bc1": "present", "bc2": "late"}})
    return fake


def test_build_copies_everything_and_changes_nothing_live(fs):
    before = {k: v for k, v in fs._docs.items()}
    counts = run(archive.build("bootcamp-2026", "Bootcamp 2026", "Snow"))
    assert counts == {"applications": 3, "judging_scores": 1, "judging_scores_withdrawn": 1,
                      "judging_decisions": 2, "groups": 1, "attendance": 1}
    for path, data in before.items():
        assert fs._docs[path] == data                                   # live untouched
        sub = {v: k for k, v in archive.COPIES.items()}.get(path[0])
        if sub:
            assert fs.peek(f"archives/bootcamp-2026/{sub}/{path[1]}") == data
    meta = fs.peek("archives/bootcamp-2026")
    assert meta["verified"] and meta["title"] == "Bootcamp 2026"
    ranking = {r["uid"]: r for r in meta["ranking"]}
    assert ranking["bc1"]["converted"] and ranking["bc1"]["name"] == "Amy Li"
    assert ranking["bc2"]["decision"] == "reject" and not ranking["bc2"]["converted"]


def test_retire_needs_a_checked_archive(fs):
    with pytest.raises(RuntimeError):
        run(archive.retire("bootcamp-2026"))
    assert fs.peek("bootcamp_scores/g1_an1")                            # nothing touched


def test_retire_moves_it_out_of_the_live_pages(fs):
    run(archive.build("bootcamp-2026", "Bootcamp 2026", "Snow"))
    out = run(archive.retire("bootcamp-2026"))
    assert out == {"applications_marked": 3, "judging_cleared": 4}
    assert all(fs.peek(f"applications/{u}")["archived"] == "bootcamp-2026" for u in ("bc1", "bc2", "x9"))
    assert fs.peek("applications/bc1")["status"] == "accepted"         # the applicant's own record stays
    assert not fs.peek_all("bootcamp_scores") and not fs.peek_all("bootcamp_decisions")
    assert fs.peek_all("bootcamp_projects") and fs.peek_all("bootcamp_attendance")   # the Bootcamp page keeps these
    # The review page no longer lists them, for anyone.
    assert run(ap._ranked_rows("an1")) == []
    assert run(ap._ranked_rows("adm", only=["bc1"])) == []
    # Analysts can't open one; admins can.
    with pytest.raises(HTTPException) as exc:
        run(ap.require_live_reviewer("bc1", ANALYST))
    assert exc.value.status_code == 403
    assert run(ap.require_live_reviewer("bc1", ADMIN)) is ADMIN


def test_the_archive_page_shows_it_all_to_admins(fs):
    run(archive.build("bootcamp-2026", "Bootcamp 2026", "Snow"))
    run(archive.retire("bootcamp-2026"))
    data = run(archive.archive_data("bootcamp-2026", ADMIN))
    apps = {a["user_id"]: a for a in data["applications"]}
    assert set(apps) == {"bc1", "bc2", "x9"} and apps["x9"]["status"] == "rejected"
    assert apps["bc1"]["review"]["entries"][0]["note"] == "Strong maths"
    assert apps["bc1"]["full_name"] == "Amy Li"                          # real names, as on the review page
    assert [s["comment"] for s in data["sheets"]] == ["Great Q&A"] and data["sheets"][0]["team"] == 8.0      # 3 + 2 × (1 + 0.5) + 1 + 1
    assert len(data["withdrawn"]) == 1 and len(data["ranking"]) == 2
    assert run(archive.listing())[0]["url"] == "/admin/archive/bootcamp-2026"
    with pytest.raises(HTTPException):
        run(archive.archive_data("no-such-archive", ADMIN))


def test_archive_pages_are_admin_only():
    import inspect
    from app.admin import require_admin
    for endpoint in (archive.archive_page, archive.archive_data, archive.archive_spreadsheet):
        assert inspect.signature(endpoint).parameters["admin"].default.dependency is require_admin


def test_review_endpoints_check_the_archive():
    import inspect
    for endpoint in (ap.applicant_cv, ap.submit_score, ap.decide, ap.message_applicant, ap.mark_waitlist):
        assert inspect.signature(endpoint).parameters["reviewer"].default.dependency is ap.require_live_reviewer
