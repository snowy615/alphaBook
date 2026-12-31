"""Tests for app.applications — the programme application and its OA.

Pinned here: the clock machinery that runs a sitting — the motivation
question (MOTIVATION_SECONDS) expiring into the estimation one
(ESTIMATION_SECONDS), and the overall session hard stop (SESSION_SECONDS),
including the case where the estimation clock runs out on its own before the
session clock would (motivation finished early). Also Bootcamp/Analyst/
Fundamental/Quant eligibility (including which programmes are currently
disabled), the Oxford email and student checks, reviewer scoring, interview
scheduling and the admin escape hatches (redo, delete). All pure functions
over plain dicts, same approach as test_interview_oa.py — no Firestore
involved.
"""

import asyncio
import re
import datetime as dt
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import applications as ap
from app import membership as mb
from app import auth as ap_auth
from app.models import User


# The closing dates and the mail-domain lookup are neutralised for every test
# file in conftest.py; TestClosingDates and TestMailDomainCheck set their own.
_REAL_DOMAIN_LOOKUP = ap._domain_takes_mail


@pytest.fixture(autouse=True)
def _no_duplicate_check_without_a_db(monkeypatch):
    """Many tests here drive start_application with _load/_save patched and
    no database at all. With nothing to look in, there's no other
    application; tests that do set up a fake database get the real check."""
    real = ap.application_using_email

    async def check(email, exclude_uid=None):
        return None if ap.db_module.db is None else await real(email, exclude_uid)
    monkeypatch.setattr(ap, "application_using_email", check)


# ── A minimal Firestore stand-in for the tests below that exercise the
# actual endpoint functions (require_reviewer, decide, submit_score) rather
# than the pure state-machine helpers above. Async to match the real client.
class _FakeDoc:
    def __init__(self, data, id=None):
        self._data = data
        self.id = id

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data else None


class _FakeDocRef:
    def __init__(self, store, key):
        self._store, self._key = store, key

    async def get(self):
        return _FakeDoc(self._store.get(self._key))

    async def set(self, data):
        self._store[self._key] = dict(data)

    async def update(self, patch):
        # Honours Firestore's dotted field paths ("reviews.r1"), which write
        # one nested field and leave its siblings alone.
        doc = self._store.setdefault(self._key, {})
        for key, value in patch.items():
            *parents, leaf = key.split(".")
            target = doc
            for part in parents:
                target = target.setdefault(part, {})
            target[leaf] = value

    async def delete(self):
        self._store.pop(self._key, None)


class _FakeCollection:
    def __init__(self, store):
        self._store = store

    def document(self, doc_id):
        return _FakeDocRef(self._store, doc_id)

    async def get(self):
        return [_FakeDoc(data, id=doc_id) for doc_id, data in self._store.items()]

    def select(self, _fields):
        return self              # the fake returns whole documents either way

    def where(self, field, _op, value):
        """Equality only, which is all the app asks of it."""
        store = self._store

        class _Query:
            def limit(self, _n):
                return self

            async def get(self):
                return [_FakeDoc(d, id=k) for k, d in store.items() if d.get(field) == value]
        return _Query()


class _FakeDB:
    def __init__(self):
        self.collections: dict = {}

    def collection(self, name):
        self.collections.setdefault(name, {})
        return _FakeCollection(self.collections[name])

    async def get_all(self, refs):
        for ref in refs:
            data = ref._store.get(ref._key)
            yield _FakeDoc(data, id=ref._key)


def rubric(total: int, fast_tracked: bool = False) -> dict:
    """A complete CV rubric that adds up to `total`, filling criteria in
    order up to each one's maximum."""
    out = {}
    for c in ap._cv_rubric_for(fast_tracked):
        top = max(o["points"] for o in c["options"])
        out[c["key"]] = min(top, total)
        total -= out[c["key"]]
    assert total == 0
    return out


def iv(total: int) -> dict:
    """A complete interview rubric adding up to `total` (0-15), with no
    CV-project penalty."""
    order = [("easy", 5), ("likability", 3), ("communication", 2), ("hard", 5)]
    out = {"cv_project": 0}
    for key, top in order:
        out[key] = min(top, total)
        total -= out[key]
    assert total == 0
    return out


def ago(seconds: float) -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds)


def make_app(
    *,
    section="motivation",
    started_seconds_ago=0.0,
    estimation_seconds_ago=0.0,
    motivation_text="",
    estimation_text="",
    status=ap.S_OA_ACTIVE,
):
    """An application mid-assessment, with both clocks set explicitly."""
    oa = {
        "started_at": ago(started_seconds_ago),
        "section": section,
        "motivation": {"prompt": ap.MOTIVATION_PROMPT, "text": motivation_text},
        "estimation": {"prompt": ap.ESTIMATION_PROMPT, "text": estimation_text},
    }
    if section == "estimation":
        oa["estimation_started_at"] = ago(estimation_seconds_ago)
    return {
        "user_id": "u1", "username": "cand", "programme": mb.M_QUANT_ANALYST,
        "status": status, "oa": oa, "flags": {"paste": 0, "left_page": 0},
    }


class TestMotivationSection:
    def test_stays_put_while_the_clock_runs(self):
        application = make_app(started_seconds_ago=60)
        assert ap.resolve(application) is False
        assert application["oa"]["section"] == "motivation"

    def test_expires_into_the_estimation_section(self):
        application = make_app(started_seconds_ago=ap.MOTIVATION_SECONDS + 1,
                               motivation_text="half an answer")
        assert ap.resolve(application) is True
        oa = application["oa"]
        assert oa["section"] == "estimation"
        # Whatever was autosaved is banked, not discarded.
        assert oa["motivation"]["text"] == "half an answer"
        assert oa["motivation"]["submitted_at"] is not None
        assert oa["estimation_started_at"] is not None

    def test_closing_early_opens_the_estimation_section(self):
        application = make_app(started_seconds_ago=90, motivation_text="done early")
        ap._close_motivation(application["oa"])
        oa = application["oa"]
        assert oa["section"] == "estimation"
        assert oa["motivation"]["word_count"] == 2
        # Finishing the first answer early buys no extra time on the second —
        # its own clock simply starts now, with the full ten minutes on it.
        assert round(ap._left(oa["estimation_started_at"], ap.ESTIMATION_SECONDS)) == \
            ap.ESTIMATION_SECONDS


class TestEstimationSection:
    def test_stays_put_while_the_clock_runs(self):
        application = make_app(section="estimation", started_seconds_ago=310,
                               estimation_seconds_ago=60)
        assert ap.resolve(application) is False
        assert application["oa"]["section"] == "estimation"

    def test_live_section_is_left_alone(self):
        application = make_app(section="estimation", started_seconds_ago=310,
                               estimation_seconds_ago=10)
        assert ap.resolve(application) is False
        assert application["status"] == ap.S_OA_ACTIVE

    def test_running_out_finishes_the_whole_sitting_before_the_session_clock_would(self):
        # Motivation was finished early (used only 60s of its allotment), so
        # estimation opened early too. Its own clock can then run out well
        # before the overall session clock would — proving the estimation
        # timeout is a real, independently-reachable branch, not just the
        # session hard stop under another name.
        application = make_app(
            section="estimation", started_seconds_ago=300, estimation_seconds_ago=240,
            estimation_text="got most of the way there")
        assert ap._left(application["oa"]["started_at"], ap.SESSION_SECONDS) > 0  # session not over

        assert ap.resolve(application) is True

        oa = application["oa"]
        assert application["status"] == ap.S_SUBMITTED
        assert oa["section"] == "done"
        assert oa["estimation"]["text"] == "got most of the way there"
        assert oa["finish_reason"] == "completed"

    def test_finish_banks_the_estimation_answer(self):
        application = make_app(section="estimation", started_seconds_ago=800,
                               estimation_seconds_ago=30, estimation_text="my reasoning")
        ap._finish(application, "completed")
        oa = application["oa"]
        assert application["status"] == ap.S_SUBMITTED
        assert oa["section"] == "done"
        assert oa["estimation"]["text"] == "my reasoning"
        assert oa["estimation"]["word_count"] == 2
        assert oa["estimation"]["submitted_at"] is not None


class TestNoOverallClock:
    """Each question is timed on its own; there is no overall session clock
    that can cut the second one short."""

    def test_part_two_keeps_its_full_time_however_late_it_opened(self):
        # Well past what used to be the session deadline, but part two only
        # opened 5 seconds ago on its own clock, so it's still live.
        application = make_app(section="estimation",
                               started_seconds_ago=ap.SESSION_SECONDS + 1,
                               estimation_seconds_ago=5, estimation_text="in progress")
        assert ap.resolve(application) is False
        assert application["status"] == ap.S_OA_ACTIVE

    def test_part_two_starts_at_part_ones_deadline_not_when_next_read(self):
        # Tab closed during part one; nothing read the sitting until 60s
        # after part one ran out. Part two has been running for those 60s.
        application = make_app(started_seconds_ago=ap.MOTIVATION_SECONDS + 60)
        assert ap.resolve(application) is True
        oa = application["oa"]
        assert oa["section"] == "estimation"
        left = ap._left(oa["estimation_started_at"], ap.ESTIMATION_SECONDS)
        assert ap.ESTIMATION_SECONDS - 61 <= left <= ap.ESTIMATION_SECONDS - 59

    def test_the_view_has_no_overall_clock(self):
        application = make_app(started_seconds_ago=10)
        view = ap._oa_view(application)
        assert "session_seconds_left" not in view
        assert view["motivation"]["seconds_total"] == ap.MOTIVATION_SECONDS

    def test_an_expired_sitting_left_in_the_motivation_section_still_closes(self):
        application = make_app(started_seconds_ago=ap.SESSION_SECONDS + 30,
                               motivation_text="only ever wrote this")
        assert ap.resolve(application) is True
        assert application["status"] == ap.S_SUBMITTED
        oa = application["oa"]
        assert oa["motivation"]["text"] == "only ever wrote this"
        # Both sections are banked even though estimation was never opened.
        assert oa["estimation"]["text"] == ""
        assert oa["estimation"]["submitted_at"] is not None

    def test_a_finished_application_is_never_reopened(self):
        application = make_app(section="done", status=ap.S_SUBMITTED)
        assert ap.resolve(application) is False
        assert application["status"] == ap.S_SUBMITTED


class TestEligibility:
    def test_general_public_may_apply(self):
        assert mb.can_apply({"membership": mb.M_PUBLIC}) is True

    def test_general_member_may_apply(self):
        assert mb.can_apply({"membership": mb.M_MEMBER}) is True

    def test_an_account_with_no_membership_set_may_apply(self):
        assert mb.can_apply({}) is True

    def test_analyst_is_the_ceiling_for_both_tracks(self):
        assert mb.can_apply({"membership": mb.M_QUANT_ANALYST}) is False
        assert mb.can_apply({"membership": mb.M_FUND_ANALYST}) is False

    def test_quant_bootcamp_can_still_apply_on_to_quant_analyst(self):
        assert mb.can_apply({"membership": mb.M_QUANT_BOOTCAMP}) is True
        assert mb.apply_programmes_for(mb.M_QUANT_BOOTCAMP) == [mb.M_QUANT_ANALYST]

    def test_fundamental_bootcamp_can_still_apply_on_to_fundamental_analyst(self):
        assert mb.can_apply({"membership": mb.M_FUND_BOOTCAMP}) is True
        assert mb.apply_programmes_for(mb.M_FUND_BOOTCAMP) == [mb.M_FUND_ANALYST]

    def test_recruiters_and_hosts_are_on_the_other_side_of_the_table(self):
        assert mb.can_apply({"membership": mb.M_PUBLIC, "role": mb.ROLE_RECRUITER}) is False
        assert mb.can_apply({"membership": mb.M_PUBLIC, "role": mb.ROLE_HOST}) is False
        assert mb.can_apply({"membership": mb.M_PUBLIC, "is_admin": True}) is False

    def test_new_applicants_see_exactly_the_four_tracks(self):
        # No combined "both at once" option — apply to each separately.
        programmes = mb.apply_programmes_for(mb.M_PUBLIC)
        assert set(programmes) == {
            mb.M_FUND_BOOTCAMP, mb.M_QUANT_BOOTCAMP,
            mb.M_FUND_ANALYST, mb.M_QUANT_ANALYST,
        }


class TestOxfordEmail:
    def test_recognises_college_and_department_subdomains(self):
        assert ap.is_oxford_email("jo@merton.ox.ac.uk") is True
        assert ap.is_oxford_email("jo@admin.ox.ac.uk") is True
        assert ap.is_oxford_email("jo@ox.ac.uk") is True

    def test_case_and_whitespace_do_not_matter(self):
        assert ap.is_oxford_email("  Jo@Merton.OX.AC.UK  ") is True

    def test_rejects_lookalikes_and_other_domains(self):
        # Anchored to the end of the string, so a domain that merely contains
        # "ox.ac.uk" earlier on does not slip through.
        assert ap.is_oxford_email("jo@ox.ac.uk.evil.com") is False
        assert ap.is_oxford_email("jo@notox.ac.uk") is False
        assert ap.is_oxford_email("jo@gmail.com") is False
        assert ap.is_oxford_email("") is False
        assert ap.is_oxford_email(None) is False

    def test_an_oxford_account_needs_no_prompt(self):
        assert ap._resolve_oxford_email("jo@merton.ox.ac.uk", None) == "jo@merton.ox.ac.uk"
        # The account's own address wins even if a different one was passed in —
        # the field only exists to fill the gap for a personal account.
        assert ap._resolve_oxford_email("jo@merton.ox.ac.uk", "ignored@gmail.com") == "jo@merton.ox.ac.uk"

    def test_a_personal_account_must_supply_a_valid_oxford_address(self):
        with pytest.raises(HTTPException):
            ap._resolve_oxford_email("jo@gmail.com", None)
        with pytest.raises(HTTPException):
            ap._resolve_oxford_email("jo@gmail.com", "still-not-oxford@gmail.com")
        with pytest.raises(HTTPException):
            ap._resolve_oxford_email("jo@gmail.com", "not even an email")

    def test_a_personal_account_with_a_valid_oxford_address_is_accepted(self):
        assert ap._resolve_oxford_email("jo@gmail.com", " JO@Merton.OX.AC.UK ") == "jo@merton.ox.ac.uk"


class TestSubmissionEmail:
    """
    The one email every candidate gets fires exactly once, however many times
    the submission gets noticed — /apply/state is polled once a second while
    the OA is live, so the same completed sitting gets resolved over and over.
    """

    def _patch_io(self, monkeypatch):
        saved, sent = [], []

        async def fake_save(uid, application):
            saved.append(uid)

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None):
            sent.append({"to": to, "subject": subject})
            return True

        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        return saved, sent

    def test_resolve_and_notify_sends_once_across_repeated_polls(self, monkeypatch):
        saved, sent = self._patch_io(monkeypatch)
        application = make_app(
            section="estimation", started_seconds_ago=ap.SESSION_SECONDS + 1,
            estimation_seconds_ago=ap.ESTIMATION_SECONDS + 1, estimation_text="in progress")
        application["oxford_email"] = "jo@merton.ox.ac.uk"

        assert asyncio.run(ap._resolve_and_notify("u1", application)) is True
        assert application["status"] == ap.S_SUBMITTED
        assert len(sent) == 1
        assert sent[0]["to"] == "jo@merton.ox.ac.uk"

        # Polled again after it has already closed out: nothing left to
        # resolve, so no second email and no second save.
        saves_before = len(saved)
        assert asyncio.run(ap._resolve_and_notify("u1", application)) is False
        assert len(sent) == 1
        assert len(saved) == saves_before

    def test_finish_and_persist_sends_once_even_if_called_twice(self, monkeypatch):
        saved, sent = self._patch_io(monkeypatch)
        application = make_app(section="estimation", started_seconds_ago=800,
                               estimation_seconds_ago=30, estimation_text="my reasoning")
        application["oxford_email"] = "jo@merton.ox.ac.uk"

        asyncio.run(ap._finish_and_persist("u1", application, "completed"))
        assert application["status"] == ap.S_SUBMITTED
        assert len(sent) == 1

        # A second call (e.g. a retried request) must not send twice.
        asyncio.run(ap._finish_and_persist("u1", application, "completed"))
        assert len(sent) == 1

    def test_falls_back_to_the_account_email_with_no_oxford_email_on_file(self, monkeypatch):
        saved, sent = self._patch_io(monkeypatch)
        application = make_app(section="estimation", started_seconds_ago=800,
                               estimation_seconds_ago=30, estimation_text="my reasoning")
        application["email"] = "jo@merton.ox.ac.uk"   # no oxford_email key at all

        asyncio.run(ap._finish_and_persist("u1", application, "completed"))
        assert sent[0]["to"] == "jo@merton.ox.ac.uk"

    def test_no_address_on_file_sends_nothing_and_does_not_raise(self, monkeypatch):
        saved, sent = self._patch_io(monkeypatch)
        application = make_app(section="estimation", started_seconds_ago=800,
                               estimation_seconds_ago=30, estimation_text="my reasoning")

        asyncio.run(ap._finish_and_persist("u1", application, "completed"))
        assert sent == []
        assert application["status"] == ap.S_SUBMITTED


class TestReviewSummary:
    def test_averages_only_the_reviewers_who_gave_that_score(self):
        application = {"reviews": {
            "r1": {"reviewer_name": "Alice", "cv_rubric": rubric(8), "cv_score": 8, "interview_rubric": iv(6), "interview_score": 6},
            "r2": {"reviewer_name": "Bob", "cv_rubric": rubric(10), "cv_score": 10, "interview_score": None},
        }}
        summary = ap._review_summary(application, viewer_id="r1")
        assert summary["count"] == 2
        assert summary["cv_avg"] == 9.0
        assert summary["interview_avg"] == 6.0
        assert summary["mine"]["reviewer_name"] == "Alice"

    def test_no_reviews_yet(self):
        summary = ap._review_summary({}, viewer_id="r1")
        assert summary == {
            "count": 0, "cv_avg": None, "cv_max": 18, "interview_avg": None, "interview_max": 15,
            "cv_n": 0, "interview_n": 0,
            "entries": [], "mine": None,
        }


class TestRequireReviewer:
    def test_admin_is_always_a_reviewer(self, monkeypatch):
        monkeypatch.setattr(ap.db_module, "db", _FakeDB())
        admin = User(id="a1", username="root", is_admin=True)
        assert asyncio.run(ap.require_reviewer(admin)) is admin

    def test_quant_analyst_member_is_a_reviewer(self, monkeypatch):
        fake_db = _FakeDB()
        fake_db.collections["users"] = {"u2": {"membership": mb.M_QUANT_ANALYST}}
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        user = User(id="u2", username="alice")
        assert asyncio.run(ap.require_reviewer(user)) is user

    def test_general_member_is_refused(self, monkeypatch):
        fake_db = _FakeDB()
        fake_db.collections["users"] = {"u3": {"membership": mb.M_PUBLIC}}
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        user = User(id="u3", username="bob")
        with pytest.raises(HTTPException):
            asyncio.run(ap.require_reviewer(user))

    def test_bootcamp_member_is_refused(self, monkeypatch):
        fake_db = _FakeDB()
        fake_db.collections["users"] = {"u4": {"membership": mb.M_QUANT_BOOTCAMP}}
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        user = User(id="u4", username="cara")
        with pytest.raises(HTTPException):
            asyncio.run(ap.require_reviewer(user))


class TestScoring:
    def _patch(self, monkeypatch, application):
        fake_db, _, _ = _flow_db(monkeypatch, applications={"u1": application})
        return fake_db.collections[ap.COLLECTION]

    def _base(self, status=ap.S_SUBMITTED):
        return {"user_id": "u1", "username": "jo", "status": status, "reviews": {}}

    def test_rejects_an_out_of_range_score(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        reviewer = User(id="r1", username="alice")
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric={"easy": 6}), reviewer))
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric={"cv_project": -9}), reviewer))

    def test_requires_at_least_one_score(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        reviewer = User(id="r1", username="alice")
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(), reviewer))

    def test_cannot_score_before_the_assessment_is_submitted(self, monkeypatch):
        self._patch(monkeypatch, self._base(status=ap.S_OA_ACTIVE))
        reviewer = User(id="r1", username="alice")
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(8)), reviewer))

    def test_two_independent_reviewers_are_averaged(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        alice = User(id="r1", username="alice")
        bob = User(id="r2", username="bob")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(8), interview_rubric=iv(6)), alice))
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(10), interview_rubric=iv(8)), bob))
        assert result["review"]["count"] == 2
        assert result["review"]["cv_avg"] == 9.0
        assert result["review"]["interview_avg"] == 7.0

    def test_resubmitting_updates_your_own_score_not_a_new_one(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        alice = User(id="r1", username="alice")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(8), interview_rubric=iv(6)), alice))
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(9)), alice))
        assert result["review"]["count"] == 1
        assert result["review"]["cv_avg"] == 9.0
        # Not touched by the second call, so it's kept rather than wiped.
        assert result["review"]["interview_avg"] == 6.0

    def test_can_still_be_scored_after_a_decision(self, monkeypatch):
        self._patch(monkeypatch, self._base(status=ap.S_ACCEPTED))
        reviewer = User(id="r1", username="alice")
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(7)), reviewer))
        assert result["review"]["cv_avg"] == 7.0

    def test_a_bare_interview_number_is_refused(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        reviewer = User(id="r1", username="alice")
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_score=9), reviewer))
        assert "criteria" in exc.value.detail

    def test_an_interview_score_alone_is_enough_to_submit(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        reviewer = User(id="r1", username="alice")
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(9)), reviewer))
        assert result["review"]["interview_avg"] == 9.0

    def test_interview_scores_from_multiple_reviewers_are_averaged(self, monkeypatch):
        self._patch(monkeypatch, self._base())
        alice = User(id="r1", username="alice")
        bob = User(id="r2", username="bob")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(8)), alice))
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(6)), bob))
        assert result["review"]["interview_avg"] == 7.0

    def test_a_fast_tracked_applicant_can_still_get_an_interview_score(self, monkeypatch):
        # Written is skipped for Fast-Track, but everyone sits an interview.
        application = self._base()
        application["event_ticket"] = ap.EVENT_TICKET_FAST_TRACK
        self._patch(monkeypatch, application)
        reviewer = User(id="r1", username="alice")
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(10)), reviewer))
        assert result["review"]["interview_avg"] == 10.0


class TestRankedRows:
    def test_combined_score_folds_in_the_interview_average(self, monkeypatch):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {
            "u1": {
                "user_id": "u1", "username": "jo", "status": ap.S_SHORTLISTED,
                "reviews": {"r1": {"cv_rubric": rubric(9), "cv_score": 9,
                                   "interview_rubric": iv(15), "interview_score": 15}},
            },
        }
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        rows = asyncio.run(ap._ranked_rows(viewer_id="r1"))
        assert rows[0]["review"]["interview_avg"] == 15.0
        assert rows[0]["combined_score"] == 7.5   # mean of 9/18 and 15/15, each as /10

    def test_an_unscored_interview_does_not_drag_the_average_down(self, monkeypatch):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {
            "u1": {
                "user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED,
                "event_ticket": ap.EVENT_TICKET_FAST_TRACK,
                "reviews": {"r1": {"cv_rubric": rubric(18, fast_tracked=True), "cv_score": 18}},
            },
        }
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        rows = asyncio.run(ap._ranked_rows(viewer_id="r1"))
        assert rows[0]["combined_score"] == 10.0   # full marks on the onsite CV; nothing else scored yet


    def test_highest_score_first_then_earliest_submission(self, monkeypatch):
        """CV screen order: by CV score, then by when they submitted (earliest
        first), not by name; never-submitted last."""
        at = lambda day: dt.datetime(2026, 10, day, 12, 0, tzinfo=dt.timezone.utc)
        scored = lambda n: {"r1": {"cv_rubric": rubric(n), "cv_score": n}}
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {
            "late_low":    {"user_id": "late_low", "username": "aa", "status": ap.S_SUBMITTED, "submitted_at": at(12), "reviews": scored(9)},
            "early_low":   {"user_id": "early_low", "username": "zz", "status": ap.S_SUBMITTED, "submitted_at": at(5), "reviews": scored(9)},
            "high":        {"user_id": "high", "username": "mm", "status": ap.S_SUBMITTED, "submitted_at": at(14), "reviews": scored(15)},
            "unscored_new": {"user_id": "unscored_new", "username": "ab", "status": ap.S_SUBMITTED, "submitted_at": at(13)},
            "unscored_old": {"user_id": "unscored_old", "username": "zy", "status": ap.S_SUBMITTED, "submitted_at": at(2)},
            "not_submitted": {"user_id": "not_submitted", "username": "aaa", "status": ap.S_CV},
        }
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        rows = asyncio.run(ap._ranked_rows(viewer_id="r1"))
        assert [r["user_id"] for r in rows] == ["high", "early_low", "late_low", "unscored_old", "unscored_new", "not_submitted"]

    def test_the_page_orders_the_same_way(self):
        html = Path(ap.__file__).parent.joinpath("templates", "applications_admin.html").read_text()
        assert html.count('data-submitted="{{ r.submitted_at.timestamp() | int if r.submitted_at else \'\' }}"') == 2
        assert "const sa = submittedAt(a), sb = submittedAt(b);" in html
        assert html.index("Number(y) - Number(x)") < html.index("const sa = submittedAt(a)") < html.index("a.dataset.name.localeCompare(b.dataset.name)")


class TestDecideFlow:
    def _patch(self, monkeypatch, application):
        store = {"u1": application}

        async def fake_load(uid):
            return store.get(uid)

        async def fake_save(uid, app_):
            store[uid] = app_

        sent = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None):
            sent.append((to, subject))
            return True

        fake_db = _FakeDB()
        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return store, sent, fake_db

    def _base(self, status):
        return {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
            "email": "jo@example.com", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": mb.M_QUANT_ANALYST, "status": status,
        }

    def test_submitted_can_be_shortlisted_and_emailed(self, monkeypatch):
        store, sent, _ = self._patch(monkeypatch, self._base(ap.S_SUBMITTED))
        admin = User(id="a1", username="root", is_admin=True)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="shortlist"), admin))
        assert result["status"] == ap.S_SHORTLISTED
        assert store["u1"]["status"] == ap.S_SHORTLISTED
        assert sent == [("jo@merton.ox.ac.uk, jo@example.com", ap._DECISION_COPY[ap.S_SHORTLISTED]["subject"])]

    def test_cannot_accept_a_submitted_application_that_was_never_shortlisted(self, monkeypatch):
        _, sent, _ = self._patch(monkeypatch, self._base(ap.S_SUBMITTED))
        admin = User(id="a1", username="root", is_admin=True)
        with pytest.raises(HTTPException):
            asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), admin))
        assert sent == []   # no email fired for a decision that was refused

    def test_shortlisted_can_be_accepted_and_membership_comes_when_they_confirm(self, monkeypatch):
        store, sent, fake_db = self._patch(monkeypatch, self._base(ap.S_SHORTLISTED))
        admin = User(id="a1", username="root", is_admin=True)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), admin))
        assert result["status"] == ap.S_ACCEPTED
        assert "membership" not in fake_db.collections.get("users", {}).get("u1", {})   # an offer, not yet in
        assert sent[-1] == ("jo@merton.ox.ac.uk, jo@example.com",
                            ap._ANALYST_OFFER["subject"].format(programme=mb.M_QUANT_ANALYST))
        asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="accept"), User(id="u1", username="jo")))
        assert fake_db.collections["users"]["u1"]["membership"] == mb.M_QUANT_ANALYST

    @pytest.mark.parametrize("status", [ap.S_SUBMITTED, ap.S_SHORTLISTED])
    def test_reject_is_allowed_from_submitted_or_shortlisted(self, monkeypatch, status):
        store, sent, _ = self._patch(monkeypatch, self._base(status))
        admin = User(id="a1", username="root", is_admin=True)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), admin))
        assert result["status"] == ap.S_REJECTED
        assert sent[-1][1] == ap._DECISION_COPY[ap.S_REJECTED]["subject"]

    @pytest.mark.parametrize("status", [ap.S_CV, ap.S_OA_READY, ap.S_OA_ACTIVE])
    def test_no_decision_is_possible_before_submission(self, monkeypatch, status):
        self._patch(monkeypatch, self._base(status))
        admin = User(id="a1", username="root", is_admin=True)
        for decision in ("shortlist", "accept", "reject"):
            with pytest.raises(HTTPException):
                asyncio.run(ap.decide("u1", ap.Decision(decision=decision), admin))

    @pytest.mark.parametrize("status,decision,expected", [
        (ap.S_SHORTLISTED, "shortlist", "Already shortlisted by kim"),
        (ap.S_ACCEPTED, "accept", "Already accepted by kim"),
        (ap.S_ACCEPTED, "reject", "Already accepted by kim"),
        (ap.S_REJECTED, "shortlist", "Already rejected by kim"),
    ])
    def test_a_second_decision_from_an_out_of_date_page_says_who_got_there_first(
            self, monkeypatch, status, decision, expected):
        _, sent, _ = self._patch(monkeypatch, {**self._base(status), "shortlisted_by": "kim", "decided_by": "kim",
                                               "shortlisted_at": dt.datetime(2026, 10, 12, 21, 0, tzinfo=dt.timezone.utc),
                                               "decided_at": dt.datetime(2026, 10, 12, 21, 0, tzinfo=dt.timezone.utc)})
        with pytest.raises(HTTPException) as e:
            asyncio.run(ap.decide("u1", ap.Decision(decision=decision), User(id="a1", username="root")))
        assert e.value.status_code == 409 and e.value.detail.startswith(expected + " on 12 Oct, 22:00")
        assert sent == []

    def test_a_fast_tracked_applicant_can_be_shortlisted_just_like_anyone_else(self, monkeypatch):
        # Fast-Track skips the written assessment, not the interview — the
        # shortlist/accept/reject pipeline (and the scheduling that follows
        # it) has to work exactly the same for them.
        application = self._base(ap.S_SUBMITTED)
        application["event_ticket"] = ap.EVENT_TICKET_FAST_TRACK
        store, sent, _ = self._patch(monkeypatch, application)
        admin = User(id="a1", username="root", is_admin=True)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="shortlist"), admin))
        assert result["status"] == ap.S_SHORTLISTED
        assert store["u1"]["status"] == ap.S_SHORTLISTED

    def test_a_decided_application_cannot_be_decided_again(self, monkeypatch):
        self._patch(monkeypatch, self._base(ap.S_ACCEPTED))
        admin = User(id="a1", username="root", is_admin=True)
        with pytest.raises(HTTPException):
            asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), admin))

    def test_a_non_admin_analyst_can_shortlist(self, monkeypatch):
        # The bug this covers: shortlisting was accidentally as narrow as
        # accept/reject, so an Analyst reviewer — who can already score CVs
        # and schedule interviews — couldn't move a submitted application
        # into the interview stage at all.
        store, sent, _ = self._patch(monkeypatch, self._base(ap.S_SUBMITTED))
        analyst = User(id="r1", username="priya", is_admin=False)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="shortlist"), analyst))
        assert result["status"] == ap.S_SHORTLISTED
        assert store["u1"]["status"] == ap.S_SHORTLISTED
        assert store["u1"]["shortlisted_by"] == "priya"

    def test_a_non_admin_analyst_can_accept(self, monkeypatch):
        # Accept/reject are open to any reviewer too — the safeguard against
        # a bad call is the client-side "are you sure, do you have approval"
        # confirmation plus every decision being attributed, not a 403.
        store, sent, _ = self._patch(monkeypatch, self._base(ap.S_SHORTLISTED))
        analyst = User(id="r1", username="priya", is_admin=False)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), analyst))
        assert result["status"] == ap.S_ACCEPTED
        assert store["u1"]["decided_by"] == "priya"

    def test_a_non_admin_analyst_can_reject(self, monkeypatch):
        store, sent, _ = self._patch(monkeypatch, self._base(ap.S_SUBMITTED))
        analyst = User(id="r1", username="priya", is_admin=False)
        result = asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), analyst))
        assert result["status"] == ap.S_REJECTED
        assert store["u1"]["decided_by"] == "priya"


class TestRejectionEmailWording:
    """Analyst rejections read differently from Bootcamp ones — Analyst
    recruiting runs in cycles, so "next cycle" is the accurate term, while
    Bootcamp keeps the more casual "a future round" wording."""

    def _patch(self, monkeypatch, application):
        store = {"u1": application}

        async def fake_load(uid):
            return store.get(uid)

        async def fake_save(uid, app_):
            store[uid] = app_

        sent = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None):
            sent.append(body_html)
            return True

        fake_db = _FakeDB()
        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return sent

    def _base(self, programme, status=ap.S_SUBMITTED):
        return {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
            "email": "jo@example.com", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": programme, "status": status,
        }

    def test_an_analyst_rejection_mentions_the_next_cycle(self, monkeypatch):
        sent = self._patch(monkeypatch, self._base(mb.M_QUANT_ANALYST))
        admin = User(id="a1", username="root", is_admin=True)
        asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), admin))
        assert "next cycle" in sent[0]
        assert "future round" not in sent[0]

    def test_a_bootcamp_rejection_keeps_the_original_wording(self, monkeypatch):
        sent = self._patch(monkeypatch, self._base(mb.M_QUANT_BOOTCAMP))
        admin = User(id="a1", username="root", is_admin=True)
        asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), admin))
        assert "future round" in sent[0]
        assert "next cycle" not in sent[0]


class TestOxfordStudentConfirmation:
    def _patch(self, monkeypatch, user_data):
        store: dict = {}

        async def fake_user_data(uid):
            return user_data

        async def fake_load(uid):
            return store.get(uid)

        async def fake_save(uid, app_):
            store[uid] = app_

        monkeypatch.setattr(ap, "_user_data", fake_user_data)
        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        return store

    def test_general_public_must_confirm_to_start(self, monkeypatch):
        self._patch(monkeypatch, {"email": "jo@gmail.com", "membership": mb.M_PUBLIC})
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.start_application(
                ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST, oxford_email="jo@merton.ox.ac.uk",
                                     confirms_oxford_student=False),
                user))

    def test_general_public_confirmed_is_recorded(self, monkeypatch):
        store = self._patch(monkeypatch, {"email": "jo@gmail.com", "membership": mb.M_PUBLIC})
        user = User(id="u1", username="jo")
        result = asyncio.run(ap.start_application(
            ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST, oxford_email="jo@merton.ox.ac.uk",
                                 confirms_oxford_student=True),
            user))
        assert result["ok"] is True
        assert store["u1"]["confirmed_oxford_student"] is True
        assert store["u1"]["applicant_category"] == mb.M_PUBLIC

    def test_general_alpha_fund_member_does_not_need_to_confirm(self, monkeypatch):
        store = self._patch(monkeypatch, {"email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER})
        user = User(id="u1", username="jo")
        result = asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST), user))
        assert result["ok"] is True
        assert store["u1"]["confirmed_oxford_student"] is False
        assert store["u1"]["applicant_category"] == mb.M_MEMBER


class TestDisabledProgrammeRejection:
    """The Fundamental side (and the combined "Both" option) is listed as a
    choice but not actually open yet — /apply/start has to refuse it even
    though apply_programmes_for() still includes it, so a form submitted
    around the disabled UI (or a stale page) can't sneak one through."""

    def _patch(self, monkeypatch, user_data):
        store: dict = {}

        async def fake_user_data(uid):
            return user_data

        async def fake_load(uid):
            return store.get(uid)

        async def fake_save(uid, app_):
            store[uid] = app_

        monkeypatch.setattr(ap, "_user_data", fake_user_data)
        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        return store

    def test_fundamental_bootcamp_is_refused(self, monkeypatch):
        self._patch(monkeypatch, {"email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER})
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, programme=mb.M_FUND_BOOTCAMP), user))

    def test_quant_bootcamp_still_works(self, monkeypatch):
        store = self._patch(monkeypatch, {"email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER})
        user = User(id="u1", username="jo")
        result = asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_BOOTCAMP), user))
        assert result["ok"] is True
        assert store["u1"]["programme"] == mb.M_QUANT_BOOTCAMP


class TestNewApplicationAlwaysStartsAtCv:
    """
    Regression coverage for a real bug: a brand-new application used to jump
    straight to oa_ready whenever the account's profile already had a CV on
    file (common for anyone who applied before) — skipping the "would you
    like to update it?" question entirely, and skipping the stamp of this
    application's own CV snapshot along with it, since only cv-confirm does
    that. Every new application must start at the CV step regardless of
    what's already on the profile.
    """

    def _patch(self, monkeypatch, user_data):
        store: dict = {}

        async def fake_user_data(uid):
            return user_data

        async def fake_load(uid):
            return store.get(uid)

        async def fake_save(uid, app_):
            store[uid] = app_

        monkeypatch.setattr(ap, "_user_data", fake_user_data)
        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        return store

    def test_a_profile_with_an_existing_cv_still_starts_at_the_cv_step(self, monkeypatch):
        store = self._patch(monkeypatch, {
            "email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER,
            "cv_blob_path": "cvs/2027/Quant/u1.pdf",   # a CV from an earlier application
        })
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST), user))

        assert result["status"] == ap.S_CV
        stored = store["u1"]
        assert stored["status"] == ap.S_CV
        # And critically: this application has not snapshotted a CV of its
        # own yet — only cv-confirm does that, and it has not run.
        assert "cv_blob_path" not in stored

    def test_only_cv_confirm_stamps_the_applications_own_snapshot(self, monkeypatch):
        store = self._patch(monkeypatch, {
            "email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER,
            "cv_blob_path": "cvs/2027/Quant/u1.pdf", "full_name": "Jo Bloggs",
        })
        user = User(id="u1", username="jo")
        asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST), user))

        asyncio.run(ap.confirm_cv(
            ap.ConfirmCv(first_name="Jo", last_name="Bloggs", college="Merton", degree="Computer Science", year_of_study="2nd year"), user))

        assert store["u1"]["status"] == ap.S_OA_READY
        assert store["u1"]["cv_blob_path"] == "cvs/2027/Quant/u1.pdf"


class TestRedoAndDelete:
    """Admin-only escape hatches: retake the assessment, or wipe the record."""

    def _patch(self, monkeypatch, application):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {"u1": application}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        async def fake_save(uid, app_):
            fake_db.collections[ap.COLLECTION][uid] = app_

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def _submitted_application(self):
        return {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
            "email": "jo@example.com", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": mb.M_QUANT_ANALYST, "status": ap.S_SUBMITTED,
            "cv_blob_path": "cvs/x.pdf",
            "oa": {"section": "done", "answers": []},
            "reviews": {"r1": {"cv_score": 8}},
            "submitted_at": dt.datetime.now(dt.timezone.utc),
            "flags": {"paste": 1, "left_page": 0},
        }

    def test_redo_clears_oa_and_reviews_but_keeps_identity(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._submitted_application())
        admin = User(id="admin1", username="root", is_admin=True)

        result = asyncio.run(ap.redo_application("u1", admin))

        assert result["status"] == ap.S_OA_READY
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert "oa" not in stored
        assert "reviews" not in stored
        assert "submitted_at" not in stored
        assert stored["flags"] == {"paste": 0, "left_page": 0, "copy": 0, "not_fullscreen": 0, "screenshot": 0}
        # Identity, CV and programme survive a redo untouched.
        assert stored["cv_blob_path"] == "cvs/x.pdf"
        assert stored["programme"] == mb.M_QUANT_ANALYST
        assert stored["oxford_email"] == "jo@merton.ox.ac.uk"

    def test_redo_refuses_before_the_assessment_has_started(self, monkeypatch):
        application = self._submitted_application()
        application["status"] = ap.S_OA_READY
        self._patch(monkeypatch, application)
        admin = User(id="admin1", username="root", is_admin=True)

        with pytest.raises(HTTPException):
            asyncio.run(ap.redo_application("u1", admin))

    def test_redo_is_available_after_a_decision_too(self, monkeypatch):
        # An admin might want to give someone another shot even after
        # rejecting them — the redo itself doesn't re-decide anything.
        application = self._submitted_application()
        application["status"] = ap.S_REJECTED
        application["decision_note"] = "not this time"
        fake_db = self._patch(monkeypatch, application)
        admin = User(id="admin1", username="root", is_admin=True)

        result = asyncio.run(ap.redo_application("u1", admin))

        assert result["status"] == ap.S_OA_READY
        assert "decision_note" not in fake_db.collections[ap.COLLECTION]["u1"]

    def test_redo_without_a_cv_on_file_falls_back_to_the_cv_step(self, monkeypatch):
        application = self._submitted_application()
        application.pop("cv_blob_path")
        self._patch(monkeypatch, application)
        admin = User(id="admin1", username="root", is_admin=True)

        result = asyncio.run(ap.redo_application("u1", admin))

        assert result["status"] == ap.S_CV

    def test_delete_removes_the_application_entirely(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._submitted_application())
        admin = User(id="admin1", username="root", is_admin=True)

        result = asyncio.run(ap.delete_application("u1", admin))

        assert result == {"ok": True, "fast_track_released": False}
        assert "u1" not in fake_db.collections[ap.COLLECTION]

    def test_delete_a_missing_application_404s(self, monkeypatch):
        self._patch(monkeypatch, self._submitted_application())
        admin = User(id="admin1", username="root", is_admin=True)

        with pytest.raises(HTTPException):
            asyncio.run(ap.delete_application("does-not-exist", admin))


class TestAdminInterviewView:
    def test_normalises_datetimes_and_passes_through_other_fields(self):
        when = dt.datetime.now(dt.timezone.utc)
        interview = {"interviewer_name": "Priya", "when": when, "scheduled_at": when,
                     "responded_at": None, "status": "proposed"}

        view = ap._admin_interview_view(interview)

        assert view["interviewer_name"] == "Priya"
        assert view["when"] == when
        assert view["responded_at"] is None

    def test_none_in_none_out(self):
        assert ap._admin_interview_view(None) is None


class TestMyPendingInterview:
    """The admin page's "My pending interviews" tab: an interview assigned
    to the viewer that they haven't yet logged a score for."""

    def _application(self, **interview_over):
        interview = {
            "interviewer_id": "rev1", "interviewer_name": "Priya", "interviewer_email": "p@ox.ac.uk",
            "when": dt.datetime.now(dt.timezone.utc), "status": ap.INTERVIEW_PROPOSED,
            "message": "", "scheduled_at": dt.datetime.now(dt.timezone.utc), "responded_at": None,
        }
        interview.update(interview_over)
        return {"username": "jo", "programme": mb.M_QUANT_ANALYST, "status": ap.S_SHORTLISTED,
                "interview": interview}

    def test_assigned_and_unscored_is_pending(self):
        row = ap._review_row("u1", self._application(), viewer_id="rev1")
        assert row["is_my_pending_interview"] is True

    def test_someone_elses_interview_is_not_mine(self):
        row = ap._review_row("u1", self._application(), viewer_id="rev2")
        assert row["is_my_pending_interview"] is False

    def test_declined_is_not_pending(self):
        row = ap._review_row("u1", self._application(status=ap.INTERVIEW_DECLINED), viewer_id="rev1")
        assert row["is_my_pending_interview"] is False

    def test_already_scored_by_me_is_not_pending(self):
        application = self._application()
        application["reviews"] = {"rev1": {"reviewer_name": "Priya", "interview_rubric": iv(8), "interview_score": 8}}
        row = ap._review_row("u1", application, viewer_id="rev1")
        assert row["is_my_pending_interview"] is False

    def test_no_interview_is_not_pending(self):
        row = ap._review_row("u1", {"username": "jo", "status": ap.S_SHORTLISTED}, viewer_id="rev1")
        assert row["is_my_pending_interview"] is False


class TestInterviewScheduling:
    """
    The full loop: a reviewer proposes a time, the candidate confirms
    (calendar invites both ways) or declines (the interviewer is emailed to
    sort out something else directly).
    """

    def _patch(self, monkeypatch, application, users=None):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {"u1": application}
        fake_db.collections["users"] = users or {}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        async def fake_save(uid, app_):
            fake_db.collections[ap.COLLECTION][uid] = app_

        sent = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None):
            sent.append({"to": to, "cc": cc, "subject": subject, "has_ics": ics is not None,
                         "body_html": body_html, "ics": ics})
            return True

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        return fake_db, sent

    def _shortlisted_application(self):
        return {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
            "email": "jo@example.com", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": mb.M_QUANT_ANALYST, "status": ap.S_SHORTLISTED,
        }

    def _reviewer_users(self):
        return {
            "qa1": {"username": "priya", "full_name": "Priya Patel",
                    "email": "priya@ox.ac.uk", "membership": mb.M_QUANT_ANALYST},
            "admin1": {"username": "root", "full_name": "Root Admin",
                       "email": "root@ox.ac.uk", "is_admin": True},
            "noemail": {"username": "sam", "membership": mb.M_QUANT_ANALYST},   # no email — excluded
            "general": {"username": "bob", "email": "bob@ox.ac.uk"},            # not a reviewer — excluded
        }

    def test_list_reviewers_includes_admins_and_quant_analysts_with_email(self, monkeypatch):
        self._patch(monkeypatch, self._shortlisted_application(), self._reviewer_users())
        reviewers = asyncio.run(ap._list_reviewers())
        assert {r["id"] for r in reviewers} == {"qa1", "admin1"}

    def test_schedule_interview_requires_shortlisted_status(self, monkeypatch):
        application = self._shortlisted_application()
        application["status"] = ap.S_SUBMITTED
        self._patch(monkeypatch, application, self._reviewer_users())
        reviewer = User(id="qa1", username="priya")
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)

        with pytest.raises(HTTPException):
            asyncio.run(ap.schedule_interview(
                "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), reviewer))

    def test_schedule_interview_rejects_an_unknown_interviewer(self, monkeypatch):
        self._patch(monkeypatch, self._shortlisted_application(), self._reviewer_users())
        reviewer = User(id="qa1", username="priya")
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)

        with pytest.raises(HTTPException):
            asyncio.run(ap.schedule_interview(
                "u1", ap.ScheduleInterview(interviewer_id="ghost", when=when), reviewer))

    def test_booking_a_new_time_locks_reopened_availability_again(self, monkeypatch):
        application = {**self._shortlisted_application(), "availability_reopened": True,
                       "interview": {"status": ap.INTERVIEW_CONFIRMED, "interviewer_id": "qa1",
                                     "when": dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)}}
        fake_db, _ = self._patch(monkeypatch, application, self._reviewer_users())
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)
        asyncio.run(ap.schedule_interview("u1", ap.ScheduleInterview(interviewer_id="qa1", when=when),
                                          User(id="qa1", username="priya")))
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert "availability_reopened" not in stored and ap._availability_locked(stored) is True

    def test_schedule_interview_stores_and_emails_the_candidate(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch, self._shortlisted_application(), self._reviewer_users())
        reviewer = User(id="qa1", username="priya")
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)

        result = asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when,
                                        message="Looking forward to it"), reviewer))

        stored = fake_db.collections[ap.COLLECTION]["u1"]["interview"]
        # Scheduled outright: the time came from the candidate's availability,
        # so nobody confirms it.
        assert stored["status"] == ap.INTERVIEW_CONFIRMED
        assert stored["interviewer_email"] == "priya@ox.ac.uk"
        assert stored["message"] == "Looking forward to it"
        # One email on a shared thread: the candidate (both addresses) with
        # the interviewer copied in, each with the other's contact.
        assert len(sent) == 1
        assert sent[0]["to"] == "jo@merton.ox.ac.uk, jo@example.com"
        assert sent[0]["cc"] == "priya@ox.ac.uk"
        assert sent[0]["has_ics"] is True
        body = sent[0]["body_html"]
        assert "priya@ox.ac.uk" in body and "jo@merton.ox.ac.uk" in body
        assert "nothing to confirm" in body.lower()
        assert sent[0]["subject"].startswith("Alpha Fund interview scheduled for")
        assert result["interview"]["status"] == ap.INTERVIEW_CONFIRMED

    def test_a_fast_tracked_candidate_gets_scheduled_the_same_way(self, monkeypatch):
        application = self._shortlisted_application()
        application["event_ticket"] = ap.EVENT_TICKET_FAST_TRACK
        fake_db, sent = self._patch(monkeypatch, application, self._reviewer_users())
        reviewer = User(id="qa1", username="priya")
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)

        asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), reviewer))

        stored = fake_db.collections[ap.COLLECTION]["u1"]["interview"]
        assert stored["status"] == ap.INTERVIEW_CONFIRMED
        assert len(sent) == 1

    def test_schedule_interview_attaches_a_meet_link_when_gcal_is_configured(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch, self._shortlisted_application(), self._reviewer_users())
        created = []

        async def fake_create(**kwargs):
            created.append(kwargs)
            return {"event_id": "ev1", "meet_link": "https://meet.google.com/abc-defg-hij"}

        monkeypatch.setattr(ap.gcal, "create_meet_event", fake_create)
        reviewer = User(id="qa1", username="priya")
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)

        result = asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), reviewer))

        stored = fake_db.collections[ap.COLLECTION]["u1"]["interview"]
        assert stored["meet_link"] == "https://meet.google.com/abc-defg-hij"
        assert stored["gcal_event_id"] == "ev1"
        assert result["interview"]["meet_link"] == "https://meet.google.com/abc-defg-hij"
        assert created[0]["attendee_emails"] == ["jo@merton.ox.ac.uk", "jo@example.com", "priya@ox.ac.uk"]
        # The link is in the proposal email body and in the attached .ics.
        assert "https://meet.google.com/abc-defg-hij" in sent[0]["body_html"]
        assert b"https://meet.google.com/abc-defg-hij" in sent[0]["ics"]

    def test_schedule_interview_without_gcal_configured_has_no_meet_link(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch, self._shortlisted_application(), self._reviewer_users())
        monkeypatch.setattr(ap.gcal, "CONFIGURED", False)
        reviewer = User(id="qa1", username="priya")
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)

        result = asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), reviewer))

        assert result["interview"]["meet_link"] is None
        assert "meet.google.com" not in sent[0]["body_html"]

    def test_re_proposing_moves_the_existing_event_instead_of_making_a_new_one(self, monkeypatch):
        application = self._shortlisted_application()
        application["interview"] = {
            "interviewer_id": "qa1", "interviewer_name": "Priya Patel", "interviewer_email": "priya@ox.ac.uk",
            "message": "", "when": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2),
            "status": ap.INTERVIEW_PROPOSED, "scheduled_by": "priya",
            "scheduled_at": dt.datetime.now(dt.timezone.utc), "responded_at": None, "candidate_note": None,
            "meet_link": "https://meet.google.com/existing-link", "gcal_event_id": "ev-existing",
        }
        fake_db, sent = self._patch(monkeypatch, application, self._reviewer_users())
        moved = []

        async def fake_update(event_id, start, end):
            moved.append(event_id)
            return True

        async def fake_create(**kwargs):
            raise AssertionError("should not create a fresh event when moving an existing one")

        monkeypatch.setattr(ap.gcal, "update_event_time", fake_update)
        monkeypatch.setattr(ap.gcal, "create_meet_event", fake_create)
        reviewer = User(id="qa1", username="priya")
        new_when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)

        result = asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=new_when), reviewer))

        assert moved == ["ev-existing"]
        assert result["interview"]["meet_link"] == "https://meet.google.com/existing-link"
        stored = fake_db.collections[ap.COLLECTION]["u1"]["interview"]
        assert stored["gcal_event_id"] == "ev-existing"
        # Both are told it moved.
        assert sent[0]["subject"].startswith("Alpha Fund interview moved to")
        assert "replaces the earlier time" in sent[0]["body_html"]

    def _proposed_application(self):
        application = self._shortlisted_application()
        application["interview"] = {
            "interviewer_id": "qa1", "interviewer_name": "Priya Patel", "interviewer_email": "priya@ox.ac.uk",
            "message": "", "when": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2),
            "status": ap.INTERVIEW_PROPOSED, "scheduled_by": "priya",
            "scheduled_at": dt.datetime.now(dt.timezone.utc), "responded_at": None, "candidate_note": None,
        }
        return application

    def test_there_is_no_confirm_or_decline_step(self):
        assert not hasattr(ap, "confirm_interview") and not hasattr(ap, "decline_interview")
        paths = {r.path for r in ap.router.routes}
        assert "/apply/interview/confirm" not in paths and "/apply/interview/decline" not in paths

    def test_still_emails_the_candidate_when_the_interviewer_has_no_address(self, monkeypatch):
        users = self._reviewer_users()
        fake_db, sent = self._patch(monkeypatch, self._shortlisted_application(), users)
        async def reviewers():
            return [{"id": "qa1", "name": "Priya Patel", "email": ""}]
        monkeypatch.setattr(ap, "_list_reviewers", reviewers)
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
        asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), User(id="qa1", username="priya")))
        assert len(sent) == 1
        assert sent[0]["to"] == "jo@merton.ox.ac.uk, jo@example.com"
        assert sent[0]["cc"] is None

    def test_scheduling_locks_the_candidates_availability(self, monkeypatch):
        fake_db, _ = self._patch(monkeypatch, self._shortlisted_application(), self._reviewer_users())
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
        asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), User(id="qa1", username="priya")))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=[]), User(id="u1", username="jo")))
        assert "already scheduled" in exc.value.detail

    def test_redo_also_clears_a_pending_interview(self, monkeypatch):
        application = self._proposed_application()
        application["cv_blob_path"] = "cvs/x.pdf"
        fake_db, _ = self._patch(monkeypatch, application)
        admin = User(id="admin1", username="root", is_admin=True)

        result = asyncio.run(ap.redo_application("u1", admin))

        assert result["status"] == ap.S_OA_READY
        assert "interview" not in fake_db.collections[ap.COLLECTION]["u1"]


class TestStateEndpoint:
    """
    /apply/state decides three very different screens: the ceiling message
    for a Quant Analyst (regardless of any old application on file), the
    live application flow, and a decided application with or without a way
    back in.
    """

    def _patch(self, monkeypatch, users=None, applications=None):
        fake_db = _FakeDB()
        fake_db.collections["users"] = users or {}
        fake_db.collections[ap.COLLECTION] = applications or {}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def test_a_quant_analyst_sees_the_ceiling_regardless_of_old_applications(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_QUANT_ANALYST, "email": "jo@merton.ox.ac.uk"}},
            applications={"u1": {"status": ap.S_ACCEPTED, "programme": mb.M_QUANT_ANALYST}},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["status"] == "analyst"
        assert result["is_reviewer"] is True
        assert "programme" not in result   # the old application is not surfaced at all

    def test_an_admin_is_flagged_as_a_reviewer_too(self, monkeypatch):
        self._patch(monkeypatch, users={"u1": {"username": "root"}})
        user = User(id="u1", username="root", is_admin=True)

        result = asyncio.run(ap.state(user))

        assert result["is_reviewer"] is True
        assert result["eligible"] is False   # admins don't apply, they review

    def test_no_application_on_file_is_plain_none(self, monkeypatch):
        self._patch(monkeypatch, users={"u1": {"username": "jo", "membership": mb.M_PUBLIC}})
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["status"] == "none"
        assert result["programmes"] == mb.APPLY_PROGRAMMES
        assert set(result["disabled_programmes"]) == mb.DISABLED_PROGRAMMES

    def test_bootcamp_member_only_sees_analyst_as_a_choice(self, monkeypatch):
        self._patch(monkeypatch, users={"u1": {"username": "jo", "membership": mb.M_QUANT_BOOTCAMP}})
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["programmes"] == [mb.M_QUANT_ANALYST]

    def test_accepted_into_bootcamp_can_apply_again_for_analyst(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_QUANT_BOOTCAMP, "email": "jo@merton.ox.ac.uk"}},
            applications={"u1": {"status": ap.S_ACCEPTED, "programme": mb.M_QUANT_BOOTCAMP,
                                 "oxford_email": "jo@merton.ox.ac.uk",
                                 "offer_response": {"response": "accepted"}}},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["status"] == ap.S_ACCEPTED
        assert result["decision"] == ap.S_ACCEPTED
        assert result["can_apply_again"] is True

    def test_rejected_general_public_can_try_again(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC, "email": "jo@merton.ox.ac.uk"}},
            applications={"u1": {"status": ap.S_REJECTED, "programme": mb.M_QUANT_BOOTCAMP,
                                 "oxford_email": "jo@merton.ox.ac.uk"}},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["can_apply_again"] is True

    def test_a_live_application_is_shown_as_is_with_no_reapply_flag(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC}},
            applications={"u1": {"status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP}},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["status"] == ap.S_CV
        assert "can_apply_again" not in result


class TestReapplyAfterDecision:
    def _patch(self, monkeypatch, users, applications):
        fake_db = _FakeDB()
        fake_db.collections["users"] = users
        fake_db.collections[ap.COLLECTION] = applications

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        async def fake_save(uid, app_):
            fake_db.collections[ap.COLLECTION][uid] = app_

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def test_bootcamp_member_can_start_a_fresh_analyst_application(self, monkeypatch):
        fake_db = self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_QUANT_BOOTCAMP,
                          "email": "jo@merton.ox.ac.uk", "cv_blob_path": "cvs/old.pdf"}},
            applications={"u1": {"status": ap.S_ACCEPTED, "programme": mb.M_QUANT_BOOTCAMP,
                                 "decided_at": dt.datetime.now(dt.timezone.utc),
                                 "offer_response": {"response": "accepted"}}},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.start_application(
            ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST), user))

        assert result["ok"] is True
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["programme"] == mb.M_QUANT_ANALYST
        # Always the CV step, even though their profile already has one on
        # file from the Bootcamp application — that's what makes the "would
        # you like to update it?" question actually get asked, and stamps
        # this new application's own CV snapshot via cv-confirm.
        assert stored["status"] == ap.S_CV
        assert stored["previous_application"]["programme"] == mb.M_QUANT_BOOTCAMP
        assert stored["previous_application"]["status"] == ap.S_ACCEPTED

    def test_bootcamp_member_cannot_choose_bootcamp_again(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_QUANT_BOOTCAMP, "email": "jo@merton.ox.ac.uk"}},
            applications={},
        )
        user = User(id="u1", username="jo")

        with pytest.raises(HTTPException):
            asyncio.run(ap.start_application(
                ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_BOOTCAMP), user))

    def test_a_live_application_still_cannot_be_restarted(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC, "email": "jo@merton.ox.ac.uk"}},
            applications={"u1": {"status": ap.S_SUBMITTED, "programme": mb.M_QUANT_BOOTCAMP}},
        )
        user = User(id="u1", username="jo")

        with pytest.raises(HTTPException):
            asyncio.run(ap.start_application(
                ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_ANALYST), user))


class TestAvailabilityWindow:
    """The pure grid math: a fixed London-time window for this admissions
    cycle (Oct 1-23), floored at the real 'today' so nobody is ever offered
    a slot in the past. Oct 2026 is entirely inside British Summer Time
    (it ends 25 Oct 2026), so London is a stable UTC+1 throughout — every
    slot below is written as 08:00 UTC = 09:00 London for that reason."""

    def _freeze(self, monkeypatch, when: dt.datetime) -> None:
        monkeypatch.setattr(ap, "_now", lambda: when)

    def test_window_start_floors_at_the_configured_start_date(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        start, end = ap._availability_window()
        assert start == ap.AVAILABILITY_WINDOW_START
        assert end == ap.AVAILABILITY_WINDOW_END

    def test_window_start_advances_with_todays_london_date(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 10, 10, 12, 0, tzinfo=dt.timezone.utc))
        start, end = ap._availability_window()
        assert start == dt.date(2026, 10, 10)
        assert end == ap.AVAILABILITY_WINDOW_END

    def test_keeps_a_well_formed_whole_hour_london_slot(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        out = ap._valid_availability_slots(["2026-10-05T08:00:00+00:00"])
        assert out == ["2026-10-05T08:00:00+00:00"]

    def test_drops_a_slot_not_on_the_half_hour(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        out = ap._valid_availability_slots(["2026-10-05T08:15:00+00:00"])
        assert out == []

    def test_keeps_half_hour_slots_through_to_six_thirty(self, monkeypatch):
        # Interviews are 30 minutes, so each slot is one: 09:00 and 09:30
        # London are separate choices, and 18:30 is the last (ends 19:00).
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        out = ap._valid_availability_slots([
            "2026-10-05T08:00:00+00:00", "2026-10-05T08:30:00+00:00",   # 09:00, 09:30 London
            "2026-10-05T17:30:00+00:00",                                # 18:30 London
        ])
        assert out == ["2026-10-05T08:00:00+00:00", "2026-10-05T08:30:00+00:00",
                       "2026-10-05T17:30:00+00:00"]

    def test_drops_a_slot_outside_7am_7pm_london(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        out = ap._valid_availability_slots([
            "2026-10-05T05:00:00+00:00",   # 06:00 London — before the window opens
            "2026-10-05T18:00:00+00:00",   # 19:00 London — after it closes
        ])
        assert out == []

    def test_drops_a_slot_before_october_1_or_after_october_25(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        too_early = "2026-09-30T08:00:00+00:00"
        too_late = "2026-10-26T08:00:00+00:00"
        in_window = "2026-10-05T08:00:00+00:00"
        out = ap._valid_availability_slots([too_early, too_late, in_window])
        assert out == [in_window]

    def test_a_slot_today_or_earlier_is_dropped_once_the_window_has_advanced(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 10, 10, 12, 0, tzinfo=dt.timezone.utc))
        yesterday = "2026-10-09T08:00:00+00:00"
        today = "2026-10-10T08:00:00+00:00"
        out = ap._valid_availability_slots([yesterday, today])
        assert out == [today]

    def test_deduplicates_and_sorts(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        out = ap._valid_availability_slots([
            "2026-10-06T09:00:00+00:00", "2026-10-05T08:00:00+00:00", "2026-10-05T08:00:00+00:00",
        ])
        assert out == ["2026-10-05T08:00:00+00:00", "2026-10-06T09:00:00+00:00"]

    def test_ignores_garbage_values_instead_of_raising(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        out = ap._valid_availability_slots(["not-a-date", "", "2026-10-05T08:00:00+00:00"])
        assert out == ["2026-10-05T08:00:00+00:00"]

    def test_caps_at_the_maximum_slot_count(self, monkeypatch):
        self._freeze(monkeypatch, dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        monkeypatch.setattr(ap, "AVAILABILITY_MAX_SLOTS", 3)
        raw = [f"2026-10-0{d}T08:00:00+00:00" for d in range(1, 10)]
        out = ap._valid_availability_slots(raw)
        assert len(out) == 3


class TestAvailabilityEndpoint:
    """POST /apply/availability — only while shortlisted, locked once the
    interview itself is confirmed."""

    def _patch(self, monkeypatch, application):
        store = {"u1": application}

        async def fake_load(uid):
            return store.get(uid)

        async def fake_save(uid, app_):
            store[uid] = app_

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        return store

    def _shortlisted(self, **extra):
        base = {
            "user_id": "u1", "username": "jo", "status": ap.S_SHORTLISTED,
            "shortlisted_at": dt.datetime(2026, 9, 16, 12, 0, tzinfo=dt.timezone.utc),
        }
        base.update(extra)
        return base

    def test_requires_an_application_on_file(self, monkeypatch):
        self._patch(monkeypatch, None)
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=[]), user))

    def test_requires_shortlisted_status(self, monkeypatch):
        self._patch(monkeypatch, self._shortlisted(status=ap.S_SUBMITTED))
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=[]), user))

    def test_locked_once_the_interview_is_confirmed(self, monkeypatch):
        application = self._shortlisted(interview={"status": ap.INTERVIEW_CONFIRMED})
        self._patch(monkeypatch, application)
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=[]), user))

    def test_still_editable_while_an_interview_is_only_proposed(self, monkeypatch):
        monkeypatch.setattr(ap, "_now", lambda: dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        application = self._shortlisted(interview={"status": ap.INTERVIEW_PROPOSED})
        store = self._patch(monkeypatch, application)
        user = User(id="u1", username="jo")
        slots = ["2026-10-05T08:00:00+00:00"]

        result = asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=slots), user))

        assert result["availability"] == slots
        assert store["u1"]["availability"] == slots

    def test_saves_and_filters_out_of_window_slots(self, monkeypatch):
        monkeypatch.setattr(ap, "_now", lambda: dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc))
        application = self._shortlisted()
        store = self._patch(monkeypatch, application)
        user = User(id="u1", username="jo")
        slots = ["2026-10-05T08:00:00+00:00", "2026-10-05T08:30:00+00:00",
                 "2026-10-05T08:15:00+00:00", "not-a-date"]

        result = asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=slots), user))

        assert result["availability"] == ["2026-10-05T08:00:00+00:00", "2026-10-05T08:30:00+00:00"]
        assert store["u1"]["availability_slot_minutes"] == 30
        assert "availability_updated_at" in store["u1"]


class TestAvailabilityInState:
    """/apply/state surfaces the candidate's own picks once shortlisted, and
    locks them out once the interview is confirmed."""

    def _patch(self, monkeypatch, application):
        fake_db = _FakeDB()
        fake_db.collections["users"] = {"u1": {"username": "jo", "membership": mb.M_PUBLIC}}
        fake_db.collections[ap.COLLECTION] = {"u1": application}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def test_shortlisted_state_carries_availability(self, monkeypatch):
        shortlisted_at = dt.datetime(2026, 9, 16, 12, 0, tzinfo=dt.timezone.utc)
        application = {
            "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_ANALYST,
            "shortlisted_at": shortlisted_at, "availability": ["2026-10-05T08:00:00+00:00"],
        }
        self._patch(monkeypatch, application)
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        # Saved before the half-hour grid: one entry meant the whole hour, so
        # it reads back as both of that hour's half-hour slots.
        assert result["availability"] == ["2026-10-05T08:00:00+00:00", "2026-10-05T08:30:00+00:00"]
        assert result["availability_locked"] is False

    def test_half_hour_availability_reads_back_as_saved(self, monkeypatch):
        application = {
            "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_ANALYST,
            "shortlisted_at": dt.datetime(2026, 9, 16, 12, 0, tzinfo=dt.timezone.utc),
            "availability": ["2026-10-05T08:30:00+00:00"], "availability_slot_minutes": 30,
        }
        self._patch(monkeypatch, application)
        result = asyncio.run(ap.state(User(id="u1", username="jo")))
        assert result["availability"] == ["2026-10-05T08:30:00+00:00"]

    def test_locked_once_confirmed(self, monkeypatch):
        application = {
            "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_ANALYST,
            "shortlisted_at": dt.datetime.now(dt.timezone.utc),
            "interview": {"status": ap.INTERVIEW_CONFIRMED},
        }
        self._patch(monkeypatch, application)
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["availability_locked"] is True

    def test_not_carried_for_other_statuses(self, monkeypatch):
        application = {"status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST}
        self._patch(monkeypatch, application)
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert "availability" not in result
        assert "shortlisted_at" not in result


class TestExportApplications:
    """GET /apply/admin/export.xlsx — the same ranked rows as the admin page,
    flattened into one spreadsheet."""

    def _patch(self, monkeypatch, applications):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = applications
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def _application(self, **extra):
        base = {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
            "email": "jo@example.com", "oxford_email": "jo@merton.ox.ac.uk",
            "applicant_category": mb.M_PUBLIC, "programme": mb.M_QUANT_ANALYST,
            "status": ap.S_SHORTLISTED,
            "shortlisted_at": dt.datetime(2026, 9, 16, 12, 0, tzinfo=dt.timezone.utc),
            "availability": ["2026-09-16T09:00:00+00:00"],
            "oa": {
                "motivation": {"text": "Because quant finance.", "word_count": 3, "seconds_used": 120},
                "estimation": {"text": "Roughly a million.", "word_count": 3, "seconds_used": 300},
            },
            "reviews": {"r1": {"reviewer_name": "Priya", "cv_rubric": rubric(8), "cv_score": 8, "cv_max": 15,
                               "note": "Strong"}},
        }
        base.update(extra)
        return base

    def test_export_produces_a_workbook_with_one_row_per_applicant(self, monkeypatch):
        from openpyxl import load_workbook
        self._patch(monkeypatch, {"u1": self._application()})
        reviewer = User(id="admin1", username="root", is_admin=True)

        response = asyncio.run(ap.export_applications(reviewer))
        wb = load_workbook(_read_streaming(response))

        ws = wb.active
        headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
        assert "Motivation text" in headers
        assert "Availability submitted" in headers
        assert ws.max_row == 2   # header + one applicant

        row = {headers[i]: c.value for i, c in enumerate(next(ws.iter_rows(min_row=2, max_row=2)))}
        assert row["Username"] == "jo"
        assert row["Motivation text"] == "Because quant finance."
        assert row["CV avg (/18)"] == 8
        assert "16 Sep 2026" in row["Availability submitted"]
        assert "London" in row["Availability submitted"]

    def test_export_handles_an_applicant_with_no_availability(self, monkeypatch):
        from openpyxl import load_workbook
        self._patch(monkeypatch, {"u1": self._application(availability=[], reviews={})})
        reviewer = User(id="admin1", username="root", is_admin=True)

        response = asyncio.run(ap.export_applications(reviewer))
        wb = load_workbook(_read_streaming(response))

        ws = wb.active
        headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
        row = {headers[i]: c.value for i, c in enumerate(next(ws.iter_rows(min_row=2, max_row=2)))}
        assert row["Availability submitted"] == "None submitted"


def _read_streaming(response):
    """Drain a StreamingResponse's async body iterator into a seekable buffer."""
    async def _drain():
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return b"".join(chunks)
    import io as _io
    return _io.BytesIO(asyncio.run(_drain()))


class TestEventTicketEndpoint:
    """POST /apply/event-ticket — General Attendance, Fast-Track CV Clinic
    (capped), or not attending, chosen once before the CV step."""

    def _patch(self, monkeypatch, application, other_applications=None):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {"u1": application, **(other_applications or {})}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        async def fake_save(uid, app_):
            fake_db.collections[ap.COLLECTION][uid] = app_

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def _cv_stage_application(self, **extra):
        base = {"user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST, "status": ap.S_CV}
        base.update(extra)
        return base

    def test_requires_an_application_on_file(self, monkeypatch):
        self._patch(monkeypatch, None)
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="general"), user))

    def test_only_available_at_the_cv_stage(self, monkeypatch):
        self._patch(monkeypatch, self._cv_stage_application(status=ap.S_OA_READY))
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="general"), user))

    def test_unknown_ticket_is_rejected(self, monkeypatch):
        self._patch(monkeypatch, self._cv_stage_application())
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="vip"), user))

    def test_general_attendance_is_recorded(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._cv_stage_application())
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="general"), user))

        assert result["event_ticket"] == "general"
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "general"
        assert "event_registered_at" in fake_db.collections[ap.COLLECTION]["u1"]

    def test_not_attending_is_recorded_as_none(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._cv_stage_application())
        user = User(id="u1", username="jo")

        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), user))

        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "none"

    def test_fast_track_succeeds_under_capacity(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._cv_stage_application())
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))

        assert result["event_ticket"] == "fast_track"
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "fast_track"

    def test_fast_track_is_refused_once_capacity_is_reached(self, monkeypatch):
        others = {
            f"other{i}": {"user_id": f"other{i}", "status": ap.S_CV, "event_ticket": "fast_track"}
            for i in range(ap.FAST_TRACK_CAPACITY)
        }
        self._patch(monkeypatch, self._cv_stage_application(), other_applications=others)
        user = User(id="u1", username="jo")

        with pytest.raises(HTTPException):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))

    def test_reconfirming_your_own_fast_track_spot_does_not_need_a_free_place(self, monkeypatch):
        # Capacity is exactly full, but u1 already holds one of those spots —
        # re-submitting the same ticket must not be refused for lack of room.
        others = {
            f"other{i}": {"user_id": f"other{i}", "status": ap.S_CV, "event_ticket": "fast_track"}
            for i in range(ap.FAST_TRACK_CAPACITY - 1)
        }
        fake_db = self._patch(
            monkeypatch, self._cv_stage_application(event_ticket="fast_track"), other_applications=others)
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))

        assert result["event_ticket"] == "fast_track"
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "fast_track"

    def test_switching_off_fast_track_then_back_is_re_checked_against_capacity(self, monkeypatch):
        others = {
            f"other{i}": {"user_id": f"other{i}", "status": ap.S_CV, "event_ticket": "fast_track"}
            for i in range(ap.FAST_TRACK_CAPACITY)
        }
        self._patch(monkeypatch, self._cv_stage_application(event_ticket="general"), other_applications=others)
        user = User(id="u1", username="jo")

        with pytest.raises(HTTPException):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))


class TestConfirmCvWithApplicantInfo:
    """POST /apply/cv-confirm now also collects college/degree/year/LinkedIn,
    and a Fast-Track applicant skips straight to submitted from here."""

    def _patch(self, monkeypatch, application, user_data=None):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {"u1": application}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        async def fake_save(uid, app_):
            fake_db.collections[ap.COLLECTION][uid] = app_

        async def fake_user_data(uid):
            return user_data or {"cv_blob_path": "cvs/x.pdf", "email": "jo@example.com"}

        sent = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None):
            sent.append({"to": to, "subject": subject, "title": title})
            return True

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap, "_save", fake_save)
        monkeypatch.setattr(ap, "_user_data", fake_user_data)
        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db, sent

    def _application(self, **extra):
        base = {
            "user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST,
            "status": ap.S_CV, "oxford_email": "jo@merton.ox.ac.uk",
        }
        base.update(extra)
        return base

    def test_requires_college_degree_and_year(self, monkeypatch):
        self._patch(monkeypatch, self._application())
        user = User(id="u1", username="jo")
        with pytest.raises(HTTPException):
            asyncio.run(ap.confirm_cv(ap.ConfirmCv(first_name="Jo", last_name="Bloggs", college="", degree="CS", year_of_study="2nd year"), user))

    def test_general_ticket_stores_info_and_moves_to_oa_ready(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch, self._application(event_ticket="general"))
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.confirm_cv(
            ap.ConfirmCv(first_name="Jo", last_name="Bloggs", college="Merton", degree="Computer Science", year_of_study="2nd year",
                         linkedin="https://linkedin.com/in/jo"),
            user))

        assert result["status"] == ap.S_OA_READY
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["status"] == ap.S_OA_READY
        assert stored["college"] == "Merton"
        assert stored["degree"] == "Computer Science"
        assert stored["year_of_study"] == "2nd year"
        assert stored["linkedin"] == "https://linkedin.com/in/jo"
        assert sent == []   # no confirmation email yet — the OA hasn't been sat

    def test_fast_track_is_submitted_for_its_onsite_cv_round_with_its_own_email(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch, self._application(event_ticket="fast_track"))
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.confirm_cv(
            ap.ConfirmCv(first_name="Jo", last_name="Bloggs", college="Merton", degree="Computer Science", year_of_study="2nd year"), user))

        assert result["status"] == ap.S_SUBMITTED
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["status"] == ap.S_SUBMITTED
        assert "submitted_at" in stored and "shortlisted_at" not in stored
        assert "oa" not in stored   # never sat one
        assert len(sent) == 1
        assert sent[0]["to"] == "jo@merton.ox.ac.uk, jo@example.com"   # Oxford email and sign-in email
        assert sent[0]["title"] == "Application received"

    def test_fast_track_confirmation_email_is_sent_only_once(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch, self._application(event_ticket="fast_track"))
        user = User(id="u1", username="jo")
        payload = ap.ConfirmCv(first_name="Jo", last_name="Bloggs", college="Merton", degree="Computer Science", year_of_study="2nd year")

        asyncio.run(ap.confirm_cv(payload, user))
        # A second call while still "submitted" is a no-op per the existing
        # (status not in (cv, oa_ready)) guard — confirms it doesn't re-send.
        asyncio.run(ap.confirm_cv(payload, user))

        assert len(sent) == 1

    def test_general_and_none_tickets_both_require_the_written_assessment(self, monkeypatch):
        for ticket in ("general", "none", None):
            fake_db, _ = self._patch(monkeypatch, self._application(event_ticket=ticket))
            user = User(id="u1", username="jo")
            result = asyncio.run(ap.confirm_cv(
                ap.ConfirmCv(first_name="Jo", last_name="Bloggs", college="Merton", degree="CS", year_of_study="1st year"), user))
            assert result["status"] == ap.S_OA_READY


class TestEventRegistrationInState:
    """/apply/state carries the event ticket, Fast-Track capacity, and the
    college/degree/year/LinkedIn fields while at the cv stage, and keeps
    is_fast_tracked available at every later stage too."""

    def _patch(self, monkeypatch, users=None, applications=None):
        fake_db = _FakeDB()
        fake_db.collections["users"] = users or {}
        fake_db.collections[ap.COLLECTION] = applications or {}

        async def fake_load(uid):
            return fake_db.collections[ap.COLLECTION].get(uid)

        monkeypatch.setattr(ap, "_load", fake_load)
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def test_cv_stage_exposes_ticket_capacity_and_info_fields(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC}},
            applications={"u1": {
                "status": ap.S_CV, "programme": mb.M_QUANT_ANALYST, "event_ticket": "fast_track",
                "college": "Merton", "degree": "CS", "year_of_study": "2nd year",
            }},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["event_ticket"] == "fast_track"
        assert result["is_fast_tracked"] is True
        assert result["fast_track_remaining"] == ap.FAST_TRACK_CAPACITY - 1
        assert result["fast_track_capacity"] == ap.FAST_TRACK_CAPACITY
        assert result["college"] == "Merton"
        assert result["year_of_study_options"] == ap.YEAR_OF_STUDY_OPTIONS

    def test_is_fast_tracked_survives_into_submitted(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC}},
            applications={"u1": {
                "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST, "event_ticket": "fast_track",
                "submitted_at": dt.datetime.now(dt.timezone.utc),
            }},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["is_fast_tracked"] is True
        assert "fast_track_remaining" not in result   # only meaningful during ticket choice

    def test_no_ticket_chosen_yet_is_falsy(self, monkeypatch):
        self._patch(
            monkeypatch,
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC}},
            applications={"u1": {"status": ap.S_CV, "programme": mb.M_QUANT_ANALYST}},
        )
        user = User(id="u1", username="jo")

        result = asyncio.run(ap.state(user))

        assert result["event_ticket"] is None
        assert result["is_fast_tracked"] is False


class TestChoiceIsTheEventSignup:
    """The application's event step and the events page are one sign-up."""

    def _patch(self, monkeypatch, application, signups=None):
        fake_db = _FakeDB()
        fake_db.collections[ap.COLLECTION] = {"u1": application}
        fake_db.collections["event_signups"] = signups or {}
        fake_db.collections["users"] = {"u1": {"full_name": "Jo Bloggs", "email": "jo@example.com"}}
        monkeypatch.setattr(ap.db_module, "db", fake_db)
        return fake_db

    def _cv_stage(self, **extra):
        return {"user_id": "u1", "username": "jo", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP, **extra}

    def test_choosing_in_the_application_creates_the_event_signup(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._cv_stage())
        user = User(id="u1", username="jo")
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))
        signup = fake_db.collections["event_signups"]["quant-outreach_u1"]
        assert signup["ticket"] == "fast_track" and signup["email"] == "jo@example.com"

    def test_not_attending_removes_an_earlier_signup(self, monkeypatch):
        fake_db = self._patch(monkeypatch, self._cv_stage(), {"quant-outreach_u1": {
            "event_id": "quant-outreach", "user_id": "u1", "status": "confirmed", "ticket": "general"}})
        user = User(id="u1", username="jo")
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), user))
        assert "quant-outreach_u1" not in fake_db.collections["event_signups"]

    def test_the_state_reflects_a_signup_made_on_the_events_page(self, monkeypatch):
        self._patch(monkeypatch, self._cv_stage(), {"quant-outreach_u1": {
            "event_id": "quant-outreach", "user_id": "u1", "status": "confirmed", "ticket": "fast_track"}})
        user = User(id="u1", username="jo")
        result = asyncio.run(ap.state(user))
        assert result["event_signup"] == "fast_track"
        # Taken straight onto the application: no ticket choice to make again.
        assert result["event_ticket"] == "fast_track"

    def test_the_state_says_nothing_signed_up_when_there_is_no_signup(self, monkeypatch):
        self._patch(monkeypatch, self._cv_stage())
        user = User(id="u1", username="jo")
        assert asyncio.run(ap.state(user))["event_signup"] is None

    def test_someone_holding_a_place_by_signup_can_keep_it_when_it_looks_full(self, monkeypatch):
        others = {f"quant-outreach_x{i}": {"event_id": "quant-outreach", "user_id": f"x{i}",
                                           "status": "confirmed", "ticket": "fast_track"}
                  for i in range(ap.FAST_TRACK_CAPACITY - 1)}
        others["quant-outreach_u1"] = {"event_id": "quant-outreach", "user_id": "u1",
                                       "status": "confirmed", "ticket": "fast_track"}
        self._patch(monkeypatch, self._cv_stage(), others)
        user = User(id="u1", username="jo")
        result = asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))
        assert result["event_ticket"] == "fast_track"


# ── Regression tests for the application-flow bug sweep ─────────────────────
# Each class below pins one fix. They share one fake-Firestore setup: the real
# _load/_save go through it, and every outbound side effect (email, Calendar)
# is captured instead of sent.

def _flow_db(monkeypatch, applications=None, users=None, events=None, signups=None):
    fake_db = _FakeDB()
    fake_db.collections[ap.COLLECTION] = applications or {}
    fake_db.collections["users"] = users or {}
    fake_db.collections["events"] = events or {}
    fake_db.collections["event_signups"] = signups or {}
    monkeypatch.setattr(ap.db_module, "db", fake_db)

    sent, gcal_calls = [], []

    async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None):
        sent.append({"to": to, "cc": cc, "subject": subject, "body_html": body_html})
        return True

    async def fake_create(**kwargs):
        gcal_calls.append(("create", kwargs))
        return {"event_id": f"ev{len(gcal_calls)}", "meet_link": f"https://meet.google.com/new-{len(gcal_calls)}"}

    async def fake_update(event_id, start, end):
        gcal_calls.append(("update", event_id))
        return True

    async def fake_delete(event_id):
        gcal_calls.append(("delete", event_id))
        return True

    monkeypatch.setattr(ap.mailer, "send_email", fake_send)
    monkeypatch.setattr(ap.gcal, "create_meet_event", fake_create)
    monkeypatch.setattr(ap.gcal, "update_event_time", fake_update)
    monkeypatch.setattr(ap.gcal, "delete_event", fake_delete)
    return fake_db, sent, gcal_calls


class _Clock:
    """A hand-wound ap._now, so a test can step across the motivation
    deadline to the tenth of a second."""

    def __init__(self, monkeypatch):
        self.now = dt.datetime(2026, 9, 20, 12, 0, tzinfo=dt.timezone.utc)
        monkeypatch.setattr(ap, "_now", lambda: self.now)

    def advance(self, seconds):
        self.now += dt.timedelta(seconds=seconds)


class TestStalePartOneSubmit:
    """Fix 1: a part-one submit that reaches the server after a poll has
    already moved the sitting on to part two must not become part two's
    answer — let alone finish the assessment."""

    def _start(self, monkeypatch):
        clock = _Clock(monkeypatch)
        fake_db, sent, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST,
                                 "status": ap.S_OA_READY, "oxford_email": "jo@merton.ox.ac.uk",
                                 "flags": {"paste": 0, "left_page": 0}}},
            users={"u1": {"username": "jo", "cv_blob_path": "cvs/jo.pdf"}},
        )
        user = User(id="u1", username="jo")
        asyncio.run(ap.start_oa(user))
        return clock, fake_db, sent, user

    def _written(self, user, text, final, section):
        return asyncio.run(ap.submit_written(ap.WrittenSubmit(text=text, final=final, section=section), user))

    def test_the_reported_race_keeps_part_two_empty_and_live(self, monkeypatch):
        clock, fake_db, sent, user = self._start(monkeypatch)
        clock.advance(292)
        self._written(user, "draft", False, "motivation")
        clock.advance(8.3)
        asyncio.run(ap.oa_state(user))   # the poll wins the race and opens part two

        result = self._written(user, "draft plus more", True, "motivation")

        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["status"] == ap.S_OA_ACTIVE
        assert stored["oa"]["section"] == "estimation"
        assert stored["oa"]["estimation"]["text"] == ""
        assert result["section"] == "estimation" and result["stale"] is True
        assert sent == []   # nothing was finished, so no confirmation email

    def test_a_submit_inside_the_grace_period_keeps_the_last_sentence(self, monkeypatch):
        clock, fake_db, _, user = self._start(monkeypatch)
        clock.advance(292)
        self._written(user, "draft", False, "motivation")
        clock.advance(8.3)
        asyncio.run(ap.oa_state(user))
        estimation_started = fake_db.collections[ap.COLLECTION]["u1"]["oa"]["estimation_started_at"]

        self._written(user, "draft plus more", True, "motivation")

        oa = fake_db.collections[ap.COLLECTION]["u1"]["oa"]
        assert oa["motivation"]["text"] == "draft plus more"
        assert oa["motivation"]["word_count"] == 3
        # No clock moves: part one still used exactly its allotment, and
        # part two's started where the poll started it.
        assert oa["motivation"]["seconds_used"] == ap.MOTIVATION_SECONDS
        assert oa["estimation_started_at"] == estimation_started

    def test_a_submit_after_the_grace_period_is_ignored(self, monkeypatch):
        clock, fake_db, _, user = self._start(monkeypatch)
        clock.advance(292)
        self._written(user, "draft", False, "motivation")
        clock.advance(8 + ap.LATE_SUBMIT_GRACE_SECONDS + 1)
        asyncio.run(ap.oa_state(user))

        self._written(user, "draft plus much later", True, "motivation")

        oa = fake_db.collections[ap.COLLECTION]["u1"]["oa"]
        assert oa["motivation"]["text"] == "draft"
        assert oa["estimation"]["text"] == ""

    def test_a_stale_draft_never_lands_in_the_part_two_box(self, monkeypatch):
        clock, fake_db, _, user = self._start(monkeypatch)
        clock.advance(ap.MOTIVATION_SECONDS + 1)
        asyncio.run(ap.oa_state(user))

        self._written(user, "part one words", False, "motivation")

        oa = fake_db.collections[ap.COLLECTION]["u1"]["oa"]
        assert oa["estimation"]["text"] == ""
        assert fake_db.collections[ap.COLLECTION]["u1"]["status"] == ap.S_OA_ACTIVE

    def test_a_late_draft_cannot_overwrite_an_answer_submitted_early(self, monkeypatch):
        # Submitted part one early: that *is* the answer. A draft still in
        # flight from before the click mustn't replace it.
        clock, fake_db, _, user = self._start(monkeypatch)
        clock.advance(100)
        self._written(user, "my considered final answer", True, "motivation")
        clock.advance(1)

        self._written(user, "an older draft", False, "motivation")

        oa = fake_db.collections[ap.COLLECTION]["u1"]["oa"]
        assert oa["motivation"]["text"] == "my considered final answer"
        assert oa["estimation"]["text"] == ""

    def test_a_normal_final_submit_still_works_for_both_sections(self, monkeypatch):
        clock, fake_db, sent, user = self._start(monkeypatch)
        clock.advance(120)
        result = self._written(user, "why me", True, "motivation")
        assert result["section"] == "estimation"
        clock.advance(60)
        result = self._written(user, "about a million", True, "estimation")

        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert result["status"] == ap.S_SUBMITTED
        assert stored["oa"]["motivation"]["text"] == "why me"
        assert stored["oa"]["estimation"]["text"] == "about a million"
        assert stored["oa"]["estimation"]["seconds_used"] == 60
        assert len(sent) == 1

    def test_an_old_client_without_a_section_behaves_as_before(self, monkeypatch):
        clock, fake_db, _, user = self._start(monkeypatch)
        clock.advance(30)
        self._written(user, "no section sent", False, None)
        assert fake_db.collections[ap.COLLECTION]["u1"]["oa"]["motivation"]["text"] == "no section sent"


class TestStalePageFixes:
    """Pages left open while things change underneath them."""
    JS = (Path(__file__).resolve().parent.parent / "app" / "static" / "apply.js").read_text()
    ADMIN = (Path(__file__).resolve().parent.parent / "app" / "templates" / "applications_admin.html").read_text()

    def test_replying_to_an_offer_redraws_the_screen(self):
        """keyFor() decides whether to redraw; without the reply in it the
        Accept button stayed up after accepting and got pressed again."""
        key_fn = self.JS[self.JS.index("function keyFor(state)"):self.JS.index("function render(state)")]
        for field in ("state.offer_response", "state.programme", "state.availability_locked"):
            assert field in key_fn

    def test_offer_buttons_are_disabled_while_the_reply_is_sent(self):
        assert "b.disabled = true" in self.JS[self.JS.index("const respond = async"):]

    def test_every_failed_review_action_refreshes_its_card(self):
        assert self.ADMIN.count("flash(err.message, true);") == self.ADMIN.count(
            "flash(err.message, true);\n        refreshCards([userId], { quiet: true });") \
            + self.ADMIN.count("flash(err.message, true);\n          refreshCards([userId], { quiet: true });")

    def test_cards_carry_a_fingerprint_and_returning_to_the_tab_catches_up(self):
        assert self.ADMIN.count('data-ver="{{ r.v }}"') == 2
        assert "visibilitychange" in self.ADMIN and "versions[card.dataset.uid] !== card.dataset.ver" in self.ADMIN


class TestApplyJsClientFixes:
    """Fixes 1, 2 and 12 on the client. There's no JS test runner in this
    repo, so these pin the specific lines rather than the behaviour."""

    @pytest.fixture(scope="class")
    def js(self):
        from pathlib import Path
        return (Path(ap.__file__).parent / "static" / "apply.js").read_text()

    def test_left_page_is_flagged_during_either_question(self, js):
        assert 'drawnKey === "motivation" || drawnKey === "estimation"' in js
        assert 'drawnKey.startsWith("q")' not in js

    def test_written_submits_say_which_question_they_are_for(self, js):
        assert js.count("section: drawnKey") == 2

    def test_the_submitted_screen_no_longer_mentions_a_score(self, js):
        assert "and your score" not in js

    def test_the_event_choice_handles_a_past_event_and_a_held_place(self, js):
        assert "ev.is_past" in js
        assert "Your place is held" in js


class TestEventTicketAfterTheEvent:
    """Fix 3: once Quant Outreach is over, the application offers no ticket
    — in particular no Fast-Track past the assessment."""

    def _events(self, ended):
        ends = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=-1 if ended else 10)
        return {"quant-outreach": {"title": "Quant Outreach", "starts_at": ends - dt.timedelta(hours=1),
                                   "ends_at": ends, "location": "Cohen Quad"}}

    def _cv_stage(self):
        return {"u1": {"user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST, "status": ap.S_CV}}

    @pytest.mark.parametrize("ticket", ["fast_track", "general"])
    def test_attending_is_refused_once_the_event_has_ended(self, monkeypatch, ticket):
        fake_db, _, _ = _flow_db(monkeypatch, applications=self._cv_stage(), events=self._events(True))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket=ticket), User(id="u1", username="jo")))
        assert exc.value.status_code == 400
        assert "already taken place" in exc.value.detail
        assert "event_ticket" not in fake_db.collections[ap.COLLECTION]["u1"]

    def test_not_attending_still_works_after_the_event(self, monkeypatch):
        fake_db, _, _ = _flow_db(monkeypatch, applications=self._cv_stage(), events=self._events(True))
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), User(id="u1", username="jo")))
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "none"

    def test_fast_track_still_works_before_the_event(self, monkeypatch):
        fake_db, _, _ = _flow_db(monkeypatch, applications=self._cv_stage(), events=self._events(False))
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), User(id="u1", username="jo")))
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "fast_track"

    def test_the_state_says_whether_the_event_is_past(self, monkeypatch):
        _flow_db(monkeypatch, applications=self._cv_stage(), events=self._events(True))
        assert asyncio.run(ap.state(User(id="u1", username="jo")))["event"]["is_past"] is True
        _flow_db(monkeypatch, applications=self._cv_stage(), events=self._events(False))
        assert asyncio.run(ap.state(User(id="u1", username="jo")))["event"]["is_past"] is False


class TestFastTrackOnlyOnce:
    """Fix 4: a rejected Fast-Track applicant who reapplies sits the
    assessment — the surviving outreach sign-up doesn't carry them past it."""

    def _rejected_fast_track(self, monkeypatch):
        fake_db, _, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "status": ap.S_REJECTED, "programme": mb.M_QUANT_BOOTCAMP,
                                 "event_ticket": "fast_track", "decided_at": dt.datetime.now(dt.timezone.utc)}},
            users={"u1": {"username": "jo", "membership": mb.M_PUBLIC, "email": "jo@merton.ox.ac.uk"}},
            signups={"quant-outreach_u1": {"event_id": "quant-outreach", "user_id": "u1",
                                           "status": "confirmed", "ticket": "fast_track"}},
        )
        user = User(id="u1", username="jo")
        asyncio.run(ap.start_application(
            ap.StartApplication(confirms_one_track=True, programme=mb.M_QUANT_BOOTCAMP, confirms_oxford_student=True), user))
        return fake_db, user

    def test_the_breadcrumb_remembers_the_old_ticket(self, monkeypatch):
        fake_db, _ = self._rejected_fast_track(monkeypatch)
        assert fake_db.collections[ap.COLLECTION]["u1"]["previous_application"]["event_ticket"] == "fast_track"

    def test_fast_track_is_refused_on_the_reapplication(self, monkeypatch):
        fake_db, user = self._rejected_fast_track(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))
        assert exc.value.status_code == 400
        assert "only be used once" in exc.value.detail
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="general"), user))
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "general"

    def test_the_state_tells_the_client_fast_track_is_used(self, monkeypatch):
        _, user = self._rejected_fast_track(monkeypatch)
        assert asyncio.run(ap.state(user))["fast_track_used"] is True

    def test_a_first_application_can_still_use_it(self, monkeypatch):
        _flow_db(monkeypatch, applications={"u1": {"user_id": "u1", "status": ap.S_CV,
                                                    "programme": mb.M_QUANT_BOOTCAMP}})
        user = User(id="u1", username="jo")
        assert asyncio.run(ap.state(user))["fast_track_used"] is False
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"), user))


class TestReProposeWithADifferentInterviewer:
    """Fix 6: moving an event only changes its time, so a new interviewer
    gets a fresh event and the old one is removed."""

    def _proposed(self, interviewer_id):
        return {"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": mb.M_QUANT_ANALYST, "status": ap.S_SHORTLISTED,
            "interview": {"interviewer_id": interviewer_id, "status": ap.INTERVIEW_PROPOSED,
                          "when": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2),
                          "meet_link": "https://meet.google.com/old", "gcal_event_id": "ev-old"},
        }}

    def _users(self):
        return {"qaA": {"username": "priya", "full_name": "Priya A", "email": "a@ox.ac.uk",
                        "membership": mb.M_QUANT_ANALYST},
                "qaB": {"username": "ben", "full_name": "Ben B", "email": "b@ox.ac.uk",
                        "membership": mb.M_QUANT_ANALYST}}

    def test_a_new_interviewer_gets_a_new_event_and_the_old_one_goes(self, monkeypatch):
        fake_db, _, calls = _flow_db(monkeypatch, applications=self._proposed("qaA"), users=self._users())
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=4)

        result = asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qaB", when=when), User(id="qaA", username="priya")))

        assert calls[0] == ("delete", "ev-old")
        kind, kwargs = calls[1]
        assert kind == "create" and "b@ox.ac.uk" in kwargs["attendee_emails"]
        assert "a@ox.ac.uk" not in kwargs["attendee_emails"]
        assert len(calls) == 2   # no update_event_time on the old event
        assert result["interview"]["meet_link"] != "https://meet.google.com/old"
        assert fake_db.collections[ap.COLLECTION]["u1"]["interview"]["gcal_event_id"] != "ev-old"

    def test_the_same_interviewer_still_just_moves_the_event(self, monkeypatch):
        _, _, calls = _flow_db(monkeypatch, applications=self._proposed("qaA"), users=self._users())
        when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=4)
        asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qaA", when=when), User(id="qaA", username="priya")))
        assert calls == [("update", "ev-old")]


class TestInterviewEventCleanup:
    """Fix 7: reject, redo and delete take the Meet event off the calendar;
    accept leaves it alone."""

    def _app(self, status=ap.S_SHORTLISTED):
        return {"u1": {"user_id": "u1", "username": "jo", "oxford_email": "jo@merton.ox.ac.uk",
                       "programme": mb.M_QUANT_ANALYST, "status": status, "cv_blob_path": "cvs/jo.pdf",
                       "interview": {"status": ap.INTERVIEW_CONFIRMED, "gcal_event_id": "ev-live"}}}

    ADMIN = User(id="admin1", username="root", is_admin=True)

    def test_reject_removes_the_event(self, monkeypatch):
        _, _, calls = _flow_db(monkeypatch, applications=self._app())
        asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), self.ADMIN))
        assert calls == [("delete", "ev-live")]

    def test_accept_leaves_the_event(self, monkeypatch):
        _, _, calls = _flow_db(monkeypatch, applications=self._app(), users={"u1": {"username": "jo"}})
        asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), self.ADMIN))
        assert calls == []

    def test_redo_removes_the_event(self, monkeypatch):
        _, _, calls = _flow_db(monkeypatch, applications=self._app())
        asyncio.run(ap.redo_application("u1", self.ADMIN))
        assert calls == [("delete", "ev-live")]

    def test_delete_removes_the_event(self, monkeypatch):
        _, _, calls = _flow_db(monkeypatch, applications=self._app())
        asyncio.run(ap.delete_application("u1", self.ADMIN))
        assert calls == [("delete", "ev-live")]

    def test_a_calendar_failure_does_not_block_the_decision(self, monkeypatch):
        fake_db, _, _ = _flow_db(monkeypatch, applications=self._app())

        async def boom(event_id):
            raise RuntimeError("google is down")

        monkeypatch.setattr(ap.gcal, "delete_event", boom)
        asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), self.ADMIN))
        assert fake_db.collections[ap.COLLECTION]["u1"]["status"] == ap.S_REJECTED

    def test_no_event_means_nothing_to_remove(self, monkeypatch):
        apps = self._app()
        apps["u1"].pop("interview")
        _, _, calls = _flow_db(monkeypatch, applications=apps)
        asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), self.ADMIN))
        assert calls == []


class TestRedoOnAFastTrackApplication:
    """Fix 8: after a redo the applicant has written answers, and reviewers
    must see them rather than "Fast-tracked — no written assessment"."""

    def test_the_answers_show_after_a_redo(self, monkeypatch):
        from openpyxl import load_workbook
        fake_db, _, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST,
                                 "status": ap.S_SUBMITTED, "event_ticket": "fast_track",
                                 "cv_blob_path": "cvs/jo.pdf"}},
        )
        admin = User(id="admin1", username="root", is_admin=True)
        asyncio.run(ap.redo_application("u1", admin))

        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["event_ticket"] == "general"
        assert stored["redo_previous_ticket"] == "fast_track"

        # They now sit the assessment...
        stored.update({"status": ap.S_SUBMITTED, "oa": {
            "motivation": {"text": "My motivation", "seconds_used": 200},
            "estimation": {"text": "My estimate", "seconds_used": 100}}})

        row = ap._review_row("u1", stored)
        assert row["is_fast_tracked"] is False
        assert row["motivation_text"] == "My motivation"

        wb = load_workbook(_read_streaming(asyncio.run(ap.export_applications(admin))))
        ws = wb.active
        headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
        values = {headers[i]: c.value for i, c in enumerate(next(ws.iter_rows(min_row=2, max_row=2)))}
        assert values["Motivation text"] == "My motivation"
        assert values["Estimation text"] == "My estimate"

    def test_a_redone_fast_track_application_cannot_pick_fast_track_again(self, monkeypatch):
        # Redo with no CV on file lands back at the CV step, where the ticket
        # endpoint is open again — it must not become a second Fast-Track.
        fake_db, _, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST,
                                 "status": ap.S_SUBMITTED, "event_ticket": "fast_track"}},
        )
        admin = User(id="admin1", username="root", is_admin=True)
        assert asyncio.run(ap.redo_application("u1", admin))["status"] == ap.S_CV
        with pytest.raises(HTTPException):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="fast_track"),
                                               User(id="u1", username="jo")))


EVIL_NAME = 'Zed<a href="https://evil.example">click to verify</a>'


class TestEmailEscaping:
    """Fix 9: names, notes and messages typed by users or reviewers can't
    become markup in an email sent from our own address."""

    def _assert_escaped(self, body):
        assert "&lt;a href=" in body
        assert '<a href="https://evil.example">' not in body

    def test_submission_confirmation(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch)
        asyncio.run(ap._send_submission_confirmation(
            {"full_name": EVIL_NAME, "oxford_email": "z@ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP}))
        self._assert_escaped(sent[0]["body_html"])

    def test_fast_track_confirmation(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch)
        asyncio.run(ap._send_fast_track_confirmation(
            {"full_name": EVIL_NAME, "oxford_email": "z@ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP}))
        self._assert_escaped(sent[0]["body_html"])

    def test_decision_email(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch)
        asyncio.run(ap._send_decision_email(
            {"full_name": EVIL_NAME, "oxford_email": "z@ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP},
            ap.S_REJECTED))
        self._assert_escaped(sent[0]["body_html"])

    def test_reminder_escapes_the_name_and_the_admin_note(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch, applications={"u1": {
            "full_name": EVIL_NAME, "oxford_email": "z@ox.ac.uk", "status": ap.S_CV}})
        asyncio.run(ap.remind("u1", ap.RemindRequest(note="<b>soon</b>"),
                              User(id="admin1", username="root", is_admin=True)))
        body = sent[0]["body_html"]
        self._assert_escaped(body)
        assert "&lt;b&gt;soon&lt;/b&gt;" in body

    def test_interview_emails_escape_names_messages_and_notes(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch)
        application = {"user_id": "u1", "full_name": EVIL_NAME, "oxford_email": "z@ox.ac.uk",
                       "programme": mb.M_QUANT_ANALYST}
        interview = {"interviewer_name": "Eve<script>x</script>", "interviewer_email": "e@ox.ac.uk",
                     "message": '<img src=x onerror="alert(1)">', "candidate_note": EVIL_NAME,
                     "when": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)}
        asyncio.run(ap._send_interview_scheduled_email(application, interview))
        asyncio.run(ap._send_interview_scheduled_email(application, interview, dt.datetime.now(dt.timezone.utc)))

        for body in (m["body_html"] for m in sent):
            assert "<script>" not in body
            assert "<img" not in body and "&lt;img" in body
            self._assert_escaped(body)

    def test_the_plain_text_part_reads_normally(self, monkeypatch):
        # mailer.deliver derives a text part from the HTML; the escaped name
        # should come out as the literal characters, not as entities.
        from app import mailer
        captured = {}

        async def fake_gmail(to, subject, html_body, text, ics, cc):
            captured["text"] = text
            return True

        monkeypatch.setattr(mailer, "gmail_enabled", lambda: True)
        monkeypatch.setattr(mailer, "_send_via_gmail", fake_gmail)
        asyncio.run(mailer.deliver("z@ox.ac.uk", "s", "t", "<p>Hi Zed&lt;b&gt;</p>"))
        assert captured["text"] == "Hi Zed<b>\n\n--\n" + mailer.FOOTER_TEXT


class TestExportNoneScores:
    """Fix 10: a score stored as None reads as a dash, not "None"."""

    def test_reviewer_notes_show_a_dash(self, monkeypatch):
        from openpyxl import load_workbook
        _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST, "status": ap.S_SUBMITTED,
            "reviews": {"r1": {"reviewer_name": "Priya", "cv_rubric": rubric(8), "cv_score": 8, "cv_max": 15,
                               "interview_score": None}}}})
        wb = load_workbook(_read_streaming(asyncio.run(
            ap.export_applications(User(id="admin1", username="root", is_admin=True)))))
        ws = wb.active
        headers = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
        notes = next(ws.iter_rows(min_row=2, max_row=2))[headers.index("Reviewer notes")].value
        assert "None" not in notes
        assert notes == "Priya: CV 8/15, interview —"


class TestWordingFixes:
    """Fix 12, server side."""

    def test_the_cv_reminder_no_longer_claims_there_is_no_cv(self):
        body = ap._REMINDER_COPY[ap.S_CV]["body"]
        assert "don't have a CV on file" not in body
        assert "finish the CV step of your application" in body

    def test_the_state_says_whether_the_viewer_is_an_admin(self, monkeypatch):
        _flow_db(monkeypatch, users={"admin1": {"username": "root"}})
        assert asyncio.run(ap.state(User(id="admin1", username="root", is_admin=True)))["is_admin"] is True


class TestApplicantName:
    """The details step asks for a first and last name, and that's the name
    reviewers and emails use."""

    def _setup(self, monkeypatch, profile_name=""):
        fake_db, _, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST,
                                 "status": ap.S_CV, "event_ticket": "none"}},
            users={"u1": {"username": "jo", "cv_blob_path": "cvs/jo.pdf", "full_name": profile_name}},
        )
        return fake_db, User(id="u1", username="jo")

    def _confirm(self, user, first, last):
        return asyncio.run(ap.confirm_cv(ap.ConfirmCv(
            first_name=first, last_name=last, college="Merton", degree="Maths", year_of_study="2nd year"), user))

    @pytest.mark.parametrize("first,last", [("", "Bloggs"), ("Jo", ""), ("  ", "  ")])
    def test_both_names_are_required(self, monkeypatch, first, last):
        fake_db, user = self._setup(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._confirm(user, first, last)
        assert "first and last name" in exc.value.detail
        assert fake_db.collections[ap.COLLECTION]["u1"]["status"] == ap.S_CV

    def test_the_entered_name_is_stored_and_used(self, monkeypatch):
        fake_db, user = self._setup(monkeypatch, profile_name="jojo")
        self._confirm(user, "  Jo ", " van  Bloggs ")
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert (stored["first_name"], stored["last_name"]) == ("Jo", "van Bloggs")
        assert stored["full_name"] == "Jo van Bloggs"
        assert ap._review_row("u1", stored)["full_name"] == "Jo van Bloggs"
        # Saved to the profile too, replacing what was there.
        assert fake_db.collections["users"]["u1"]["full_name"] == "Jo van Bloggs"

    def test_a_blank_profile_name_is_filled_in(self, monkeypatch):
        fake_db, user = self._setup(monkeypatch)
        self._confirm(user, "Jo", "Bloggs")
        assert fake_db.collections["users"]["u1"]["full_name"] == "Jo Bloggs"

    def test_the_state_prefills_from_the_profile(self, monkeypatch):
        _, user = self._setup(monkeypatch, profile_name="Jo van Bloggs")
        out = asyncio.run(ap.state(user))
        assert (out["first_name"], out["last_name"]) == ("Jo", "van Bloggs")


class TestNoDashesInEmails:
    """No em or en dashes anywhere an applicant or interviewer reads: every
    email's subject and body, and the calendar invite attached to it."""

    DASHES = ("—", "–")

    def _capture(self, monkeypatch):
        fake_db, _, _ = _flow_db(monkeypatch)
        sent = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None):
            from app import mailer
            sent.append((subject, mailer._wrap(title, body_html, cta_label, cta_url),
                         (ics or b"").decode("utf-8")))
            return True

        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        return fake_db, sent

    def test_every_email(self, monkeypatch):
        fake_db, sent = self._capture(monkeypatch)
        admin = User(id="admin1", username="root", is_admin=True)
        application = {"user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
                       "oxford_email": "jo@merton.ox.ac.uk", "programme": mb.M_QUANT_ANALYST}
        interview = {"interviewer_name": "Priya", "interviewer_email": "p@ox.ac.uk", "message": "Hi",
                     "candidate_note": "Busy", "when": dt.datetime(2026, 10, 5, 9, tzinfo=dt.timezone.utc)}

        asyncio.run(ap._send_submission_confirmation(application))
        asyncio.run(ap._send_fast_track_confirmation(application))
        for status in (ap.S_SHORTLISTED, ap.S_ACCEPTED, ap.S_REJECTED):
            asyncio.run(ap._send_decision_email(application, status))
        asyncio.run(ap._send_decision_email({**application, "programme": mb.M_QUANT_BOOTCAMP}, ap.S_REJECTED))
        asyncio.run(ap._send_interview_scheduled_email(application, interview))
        asyncio.run(ap._send_interview_scheduled_email(application, interview, interview["when"] - dt.timedelta(days=1)))
        for status in (ap.S_CV, ap.S_OA_READY):
            fake_db.collections[ap.COLLECTION]["u1"] = {**application, "status": status}
            asyncio.run(ap.remind("u1", ap.RemindRequest(note="Soon"), admin))

        assert len(sent) == 10
        for subject, body, ics in sent:
            for dash in self.DASHES:
                assert dash not in subject, subject
                assert dash not in body, (subject, body)
                assert dash not in ics, (subject, ics)

    def test_the_sign_up_verification_email(self, monkeypatch):
        from app import auth
        sent = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, **kw):
            sent.append(subject + title + body_html + (cta_label or ""))
            return True

        monkeypatch.setattr(auth.mailer, "send_email", fake_send)
        monkeypatch.setattr(auth.fb_auth, "generate_email_verification_link", lambda *a, **k: "https://x")
        asyncio.run(auth._send_branded_verification_email("jo@ox.ac.uk", "jo"))
        assert sent and not any(d in sent[0] for d in self.DASHES)


def test_the_faq_has_no_dashes():
    from pathlib import Path
    faq = (Path(ap.__file__).parent / "templates" / "faq.html").read_text()
    assert "—" not in faq and "–" not in faq


class TestInterviewInviteMatchesTheCalendarEvent:
    """Gmail's "add to calendar" card looks the attached invite up by UID on
    the organizer's Google Calendar; pointing it anywhere else shows "Unable
    to load event". So the .ics names the real Calendar event."""

    def _users(self):
        return {"qa1": {"username": "priya", "full_name": "Priya Patel", "email": "priya@ox.ac.uk",
                        "membership": mb.M_QUANT_ANALYST}}

    def _app(self):
        return {"u1": {"user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
                       "oxford_email": "jo@merton.ox.ac.uk", "programme": mb.M_QUANT_ANALYST,
                       "status": ap.S_SHORTLISTED}}

    def test_the_invite_uses_the_google_events_uid_and_organizer(self, monkeypatch):
        fake_db, sent, _ = _flow_db(monkeypatch, applications=self._app(), users=self._users())
        captured = []

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None):
            captured.append(ics.decode())
            return True

        async def fake_create(**kwargs):
            return {"event_id": "ev9", "meet_link": "https://meet.google.com/x", "ical_uid": "ev9@google.com",
                    "organizer_email": "oxfordalphafund@gmail.com", "sequence": 0}

        monkeypatch.setattr(ap.mailer, "send_email", fake_send)
        monkeypatch.setattr(ap.gcal, "create_meet_event", fake_create)
        when = dt.datetime(2026, 10, 5, 9, tzinfo=dt.timezone.utc)
        asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=when), User(id="qa1", username="priya")))
        assert len(captured) == 1   # one email: scheduled outright
        for ics in captured:
            assert "UID:ev9@google.com\r\n" in ics
            assert "METHOD:REQUEST" in ics
            assert "ORGANIZER;CN=Alpha Fund:mailto:oxfordalphafund@gmail.com" in ics
            assert "mailto:jo@merton.ox.ac.uk" in ics and "mailto:priya@ox.ac.uk" in ics

    def test_moving_the_event_carries_its_new_sequence(self, monkeypatch):
        apps = self._app()
        apps["u1"]["interview"] = {"interviewer_id": "qa1", "status": ap.INTERVIEW_PROPOSED,
                                   "when": dt.datetime(2026, 10, 5, 9, tzinfo=dt.timezone.utc),
                                   "gcal_event_id": "ev9", "meet_link": "https://meet.google.com/x",
                                   "gcal_ical_uid": "ev9@google.com",
                                   "gcal_organizer": "oxfordalphafund@gmail.com", "gcal_sequence": 0}
        fake_db, _, _ = _flow_db(monkeypatch, applications=apps, users=self._users())

        async def fake_update(event_id, start, end):
            return {"ical_uid": "ev9@google.com", "organizer_email": "oxfordalphafund@gmail.com", "sequence": 1}

        monkeypatch.setattr(ap.gcal, "update_event_time", fake_update)
        asyncio.run(ap.schedule_interview(
            "u1", ap.ScheduleInterview(interviewer_id="qa1", when=dt.datetime(2026, 10, 6, 9, tzinfo=dt.timezone.utc)),
            User(id="qa1", username="priya")))
        interview = fake_db.collections[ap.COLLECTION]["u1"]["interview"]
        assert interview["gcal_sequence"] == 1
        assert "SEQUENCE:1" in ap._build_interview_ics(fake_db.collections[ap.COLLECTION]["u1"], interview).decode()

    def test_without_a_calendar_event_the_invite_is_published_not_requested(self):
        application = self._app()["u1"]
        interview = {"interviewer_name": "Priya", "interviewer_email": "priya@ox.ac.uk",
                     "when": dt.datetime(2026, 10, 5, 9, tzinfo=dt.timezone.utc)}
        ics = ap._build_interview_ics(application, interview).decode()
        assert "METHOD:PUBLISH" in ics


class TestCvRubric:
    """The CV round: six criteria, one option each, totalling out of 15."""

    def _patch(self, monkeypatch, **extra):
        fake_db, _, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED, **extra}})
        return fake_db

    def test_both_rubrics_add_up_to_eighteen(self):
        assert [c["key"] for c in ap.ONLINE_CV_RUBRIC] == [
            "motivation", "fermi", "major", "stem_achievements", "stem_research", "market", "academic"]
        assert [c["key"] for c in ap.ONSITE_CV_RUBRIC] == [
            "quick_question", "major", "stem_achievements", "stem_research", "market", "academic"]
        assert ap._cv_max(False) == ap._cv_max(True) == 18

    def test_the_cv_score_is_the_total_of_the_criteria(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        picks = {"motivation": 1, "fermi": 2, "major": 2, "stem_achievements": 1,
                 "stem_research": 0, "market": 3, "academic": 2}
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=picks), User(id="r1", username="al")))
        entry = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]
        assert entry["cv_score"] == 11 and entry["cv_rubric"] == picks and entry["cv_max"] == 18
        assert result["review"]["cv_avg"] == 11.0

    def test_a_half_scored_cv_is_saved_but_has_no_score_yet(self, monkeypatch):
        # The scoring view saves each pick as it's made, so a partial rubric
        # is kept; it just doesn't count until every criterion is scored.
        fake_db = self._patch(monkeypatch)
        reviewer = User(id="r1", username="al")
        partial = rubric(9)
        partial.pop("market")
        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=partial), reviewer))
        entry = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]
        assert entry["cv_rubric"] == partial and entry["cv_score"] is None
        assert result["review"]["cv_avg"] is None

        result = asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric={**partial, "market": 0}), reviewer))
        assert result["review"]["cv_avg"] == 9.0

    def test_a_criterion_can_be_unscored(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        reviewer = User(id="r1", username="al")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(9)), reviewer))
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric={**rubric(9), "major": None}), reviewer))
        entry = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]
        assert "major" not in entry["cv_rubric"] and entry["cv_score"] is None

    @pytest.mark.parametrize("key,points", [("motivation", 3), ("market", -1), ("major", 5)])
    def test_only_the_listed_options_are_accepted(self, monkeypatch, key, points):
        self._patch(monkeypatch)
        picks = {**rubric(0), key: points}
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=picks), User(id="r1", username="al")))

    def test_a_criterion_from_another_rubric_is_dropped_not_refused(self, monkeypatch):
        # Leftovers from an older rubric mustn't block a reviewer's autosave.
        fake_db = self._patch(monkeypatch)
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric={**rubric(10), "vibes": 1}),
                                    User(id="r1", username="al")))
        entry = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]
        assert "vibes" not in entry["cv_rubric"] and entry["cv_score"] == 10

    def test_a_bare_cv_number_is_refused(self, monkeypatch):
        self._patch(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_score=8), User(id="r1", username="al")))
        assert "criteria" in exc.value.detail

    def test_fast_track_is_scored_on_the_onsite_rubric(self, monkeypatch):
        fake_db = self._patch(monkeypatch, event_ticket=ap.EVENT_TICKET_FAST_TRACK)
        picks = rubric(18, fast_tracked=True)
        assert "quick_question" in picks and "motivation" not in picks
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=picks), User(id="r1", username="al")))
        entry = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]
        assert entry["cv_score"] == 18 and entry["cv_max"] == 18
        # The online rubric's picks don't complete an onsite score.
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(18)), User(id="r2", username="bo")))
        assert fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r2"]["cv_score"] is None

    def test_an_interview_score_alone_keeps_the_cv_rubric(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        reviewer = User(id="r1", username="al")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric=rubric(9)), reviewer))
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(6)), reviewer))
        entry = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]
        assert entry["cv_score"] == 9 and entry["cv_rubric"] == rubric(9) and entry["interview_score"] == 6

    def test_an_old_scale_cv_score_is_not_averaged_in(self):
        summary = ap._review_summary({"reviews": {
            "r1": {"reviewer_name": "Old", "cv_score": 8},
            "r2": {"reviewer_name": "New", "cv_rubric": rubric(12), "cv_score": 12},
        }})
        assert summary["cv_avg"] == 12.0

    def test_the_review_page_carries_the_rubric_without_the_oxford_student_box(self, monkeypatch):
        _flow_db(monkeypatch, applications={
            "u1": {"user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED,
                   "applicant_category": mb.M_PUBLIC, "confirmed_oxford_student": True,
                   "reviews": {"admin1": {"reviewer_name": "root", "cv_rubric": rubric(9), "cv_score": 9,
                                          "cv_max": 15}}},
            "u2": {"user_id": "u2", "username": "ft", "status": ap.S_SUBMITTED, "event_ticket": "fast_track"},
        })
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, User(id="admin1", username="root", is_admin=True))).body.decode()
        assert "Oxford student" not in html
        assert "STEM achievements" in html and "International medallist" in html   # the rubric, for the view
        assert "9.0<span" in html and "/15" in html
        assert "Response to quick interview question" in html                    # the onsite rubric
        assert "Academic performance" in html


class TestAutosavedScoring:
    """The scoring view saves every click and keystroke on its own: only the
    fields sent change, null clears one, and each reviewer's save touches
    only their own entry."""

    def _patch(self, monkeypatch, **extra):
        fake_db, _, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED, **extra}})
        return fake_db

    def _entry(self, fake_db, rid="r1"):
        return fake_db.collections[ap.COLLECTION]["u1"]["reviews"][rid]

    def test_only_the_fields_sent_change(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        me = User(id="r1", username="al")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(6), note="Sharp"), me))
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(cv_rubric={"major": 2}), me))
        entry = self._entry(fake_db)
        assert (entry["interview_score"], entry["cv_rubric"], entry["note"]) == (6, {"major": 2}, "Sharp")

    def test_a_score_or_the_comments_can_be_cleared(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        me = User(id="r1", username="al")
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(6), note="Sharp"), me))
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=None), me))
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(note=""), me))
        entry = self._entry(fake_db)
        assert entry["interview_score"] is None and entry["note"] == ""

    def test_comments_are_long_enough_for_real_notes(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(note="x" * 5000), User(id="r1", username="al")))
        assert len(self._entry(fake_db)["note"]) == ap.NOTE_MAX_CHARS == 2000

    def test_there_are_no_separate_written_scores(self, monkeypatch):
        # The written answers are scored inside the CV rubric; a separate
        # written or estimation score would count them twice.
        assert "written_score" not in ap.ReviewScore.model_fields
        assert "estimation_score" not in ap.ReviewScore.model_fields
        self._patch(monkeypatch, reviews={"r1": {"reviewer_name": "al", "written_score": 3,
                                                  "cv_rubric": rubric(18), "cv_score": 18}})
        rows = asyncio.run(ap._ranked_rows(viewer_id="r1"))
        assert rows[0]["combined_score"] == 10.0   # an old written score plays no part

    def test_one_reviewers_save_leaves_anothers_alone(self, monkeypatch):
        # A save writes only that reviewer's entry, so another reviewer's
        # score that landed in between (not in this request's copy of the
        # application) survives.
        fake_db = self._patch(monkeypatch)
        stale = dict(fake_db.collections[ap.COLLECTION]["u1"])

        async def stale_load(uid):
            return {**stale, "reviews": {}}

        fake_db.collections[ap.COLLECTION]["u1"]["reviews"] = {"r2": {"reviewer_name": "bo", "note": "Keen"}}
        monkeypatch.setattr(ap, "_load", stale_load)
        asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=iv(9)), User(id="r1", username="al")))
        reviews = fake_db.collections[ap.COLLECTION]["u1"]["reviews"]
        assert reviews["r2"]["note"] == "Keen" and reviews["r1"]["interview_score"] == 9

    def test_nothing_to_save_is_refused(self, monkeypatch):
        self._patch(monkeypatch)
        with pytest.raises(HTTPException):
            asyncio.run(ap.submit_score("u1", ap.ReviewScore(), User(id="r1", username="al")))


class TestScoringView:
    """The review page: four section buttons per candidate and the data the
    scoring view opens with."""

    def _render(self, monkeypatch, applications):
        _flow_db(monkeypatch, applications=applications)
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        return asyncio.run(ap.admin_applications(
            request, User(id="admin1", username="root", is_admin=True))).body.decode()

    def _data(self, html, uid):
        import json
        import re
        m = re.search(r'<script type="application/json" id="score-data-%s">(.*?)</script>' % uid, html, re.S)
        return json.loads(m.group(1))

    def test_buttons_follow_the_candidates_stage(self, monkeypatch):
        html = self._render(monkeypatch, {
            "sub": {"user_id": "sub", "username": "a", "status": ap.S_SUBMITTED, "cv_blob_path": "cvs/a.pdf"},
            "sl": {"user_id": "sl", "username": "b", "status": ap.S_SHORTLISTED,
                   "shortlisted_at": dt.datetime.now(dt.timezone.utc)},
            "ft": {"user_id": "ft", "username": "c", "status": ap.S_SUBMITTED, "event_ticket": "fast_track"},
        })
        assert "openScoring(&#34;sub&#34;, 'cv')" in html and "openScoring(&#34;sub&#34;, 'interview')" not in html
        assert "openScoring(&#34;sl&#34;, 'interview')" in html
        assert "openScoring(&#34;ft&#34;, 'cv')" in html
        assert "'written')" not in html and "'estimation')" not in html   # no separate sections
        assert "Score CV and answers" in html
        assert 'id="scOverlay"' in html and 'id="scNote"' in html

    def test_the_view_opens_with_my_saved_scores_and_comments(self, monkeypatch):
        html = self._render(monkeypatch, {"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "status": ap.S_SUBMITTED,
            "cv_blob_path": "cvs/jo.pdf",
            "oa": {"motivation": {"text": "Chess </script> club"}, "estimation": {"text": "About 30,000"}},
            "reviews": {
                "admin1": {"reviewer_name": "root", "cv_rubric": {"major": 2}, "cv_score": None,
                           "interview_rubric": iv(7), "interview_score": 7, "note": "Keen",
                           "updated_at": dt.datetime.now(dt.timezone.utc)},
                "r2": {"reviewer_name": "bo", "interview_rubric": iv(5), "interview_score": 5},
            },
        }})
        d = self._data(html, "u1")
        assert d["name"] == "Jo Bloggs" and d["cv_url"] == "/apply/admin/u1/cv"
        assert d["mine"] == {"cv_rubric": {"major": 2}, "interview_rubric": iv(7), "note": "Keen"}
        assert d["review"]["interview_avg"] == 6.0 and d["review"]["interview_n"] == 2
        assert d["estimation"] == "About 30,000"             # shown under the CV
        assert d["motivation"] == "Chess </script> club"   # safely embedded, not cut short
        assert "in progress" in html                        # my half-scored CV


class TestInterviewRubric:
    """The standard interview rubric: likability (3), communication (2), an
    easy and a hard question (5 each, scored on progress within 10 minutes,
    no hints), and a CV-project penalty of 0 to -5."""

    def _patch(self, monkeypatch):
        fake_db, _, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "status": ap.S_SHORTLISTED}})
        return fake_db

    def _score(self, rb, rid="r1"):
        return asyncio.run(ap.submit_score("u1", ap.ReviewScore(interview_rubric=rb), User(id=rid, username=rid)))

    def _entry(self, fake_db):
        return fake_db.collections[ap.COLLECTION]["u1"]["reviews"]["r1"]

    def _options(self, key):
        return {o["points"]: o["label"] for o in next(c for c in ap.INTERVIEW_RUBRIC if c["key"] == key)["options"]}

    def test_the_standard_is_fifteen_points_plus_a_cv_penalty(self):
        assert [c["key"] for c in ap.INTERVIEW_RUBRIC] == [
            "likability", "communication", "easy", "hard", "cv_project"]
        tops = {c["key"]: max(o["points"] for o in c["options"]) for c in ap.INTERVIEW_RUBRIC}
        assert tops == {"likability": 3, "communication": 2, "easy": 5, "hard": 5, "cv_project": 0}
        assert ap.INTERVIEW_MAX == 15
        assert sorted(self._options("cv_project")) == [-5, -4, -3, -2, -1, 0]

    def test_both_questions_share_the_progress_levels(self):
        easy, hard = self._options("easy"), self._options("hard")
        assert easy == hard and sorted(easy) == [0, 1, 2, 3, 4, 5]
        assert "Fully solves the problem independently within 10 minutes" in easy[5]
        assert "Little or no meaningful progress" in easy[0]
        assert not any("hint" in label.lower() for label in easy.values())

    def test_likability_two_is_the_typical_score(self):
        assert "typical score" in self._options("likability")[2]

    def test_the_score_is_the_total_less_the_penalty(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        self._score({"likability": 2, "communication": 1, "easy": 4, "hard": 3, "cv_project": 0})
        assert self._entry(fake_db)["interview_score"] == 10
        self._score({"likability": 2, "communication": 1, "easy": 4, "hard": 3, "cv_project": -5})
        assert self._entry(fake_db)["interview_score"] == 5

    def test_the_penalty_is_zero_to_minus_five_only(self, monkeypatch):
        self._patch(monkeypatch)
        for bad in (1, -6):
            with pytest.raises(HTTPException):
                self._score({"cv_project": bad})

    @pytest.mark.parametrize("easy", [0, 1, 2])
    def test_everyone_attempts_the_hard_question(self, monkeypatch, easy):
        # No gate: a low easy score doesn't zero the hard one.
        fake_db = self._patch(monkeypatch)
        self._score({"likability": 2, "communication": 1, "easy": easy, "hard": 4, "cv_project": 0})
        assert self._entry(fake_db)["interview_rubric"]["hard"] == 4

    def test_half_scored_is_kept_but_not_counted(self, monkeypatch):
        fake_db = self._patch(monkeypatch)
        result = self._score({"likability": 1, "easy": 4})
        assert self._entry(fake_db)["interview_score"] is None
        assert result["review"]["interview_avg"] is None

    def test_reviewers_are_averaged_out_of_fifteen(self, monkeypatch):
        self._patch(monkeypatch)
        self._score(iv(9), rid="r1")
        result = self._score(iv(12), rid="r2")
        assert result["review"]["interview_avg"] == 10.5 and result["review"]["interview_n"] == 2
        assert result["review"]["interview_max"] == 15

    def test_the_timer_has_three_parts_and_the_hint_schedule(self):
        parts = {t["key"]: t for t in ap.INTERVIEW_TIMERS}
        assert [t["button"] for t in ap.INTERVIEW_TIMERS] == ["Start CV", "Start easy", "Start hard"]
        assert parts["cv"]["seconds"] == 8 * 60
        for q in ("easy", "hard"):
            cues = {c["label"]: c for c in parts[q]["cues"]}
            assert parts[q]["seconds"] == 10 * 60
            assert cues["Hint 1"]["at"] == 3 * 60 and "Checkpoint 1" in cues["Hint 1"]["detail"]
            assert cues["Hint 2"]["at"] == 6 * 60 and "Checkpoint 2" in cues["Hint 2"]["detail"]
            assert cues["Stop"]["at"] == 10 * 60

    def test_the_guide_page_follows_the_standard(self, monkeypatch):
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin/interview-guide", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.interview_guide(request, User(id="r1", username="al"))).body.decode()
        assert "Interview rubric (15 points + CV penalty)" in html
        assert "Everyone attempts both questions" in html and "Clarification is allowed" in html
        assert "Checkpoint 1" in html and "3:00" in html and "6:00" in html and "daptability" not in html
        assert "fabricated" in html and "10:00" in html
        assert "\u2014" not in html   # no em dashes in the guide

class TestReviewListRanking:
    """The review list ranks by CV round score, the shortlist by the average
    of the CV and interview rounds, and "All unreviewed" shows everyone
    submitted whom nobody has finished scoring."""

    def _rows(self, monkeypatch, applications):
        _flow_db(monkeypatch, applications=applications)
        return asyncio.run(ap._ranked_rows(viewer_id="r1"))

    def test_ranked_by_cv_round_score_alone(self, monkeypatch):
        rows = self._rows(monkeypatch, {
            "hi_cv": {"user_id": "hi_cv", "username": "a", "status": ap.S_SHORTLISTED,
                      "reviews": {"r1": {"cv_rubric": rubric(14), "cv_score": 14,
                                         "interview_rubric": iv(3), "interview_score": 3}}},
            "lo_cv": {"user_id": "lo_cv", "username": "b", "status": ap.S_SHORTLISTED,
                      "reviews": {"r1": {"cv_rubric": rubric(9), "cv_score": 9,
                                         "interview_rubric": iv(15), "interview_score": 15}}},
            "none": {"user_id": "none", "username": "c", "status": ap.S_SUBMITTED},
        })
        assert [r["user_id"] for r in rows] == ["hi_cv", "lo_cv", "none"]
        assert [r["rank"] for r in rows] == [1, 2, None]
        # The shortlist's ranking is the average of the two rounds, each /10:
        # 14/15 and 3/15 vs 9/15 and 15/15.
        by_id = {r["user_id"]: r for r in rows}
        assert by_id["hi_cv"]["combined_score"] == 4.89   # 14/18 and 3/15, each as /10
        assert by_id["lo_cv"]["combined_score"] == 7.5    # 9/18 and 15/15

    def test_onsite_and_online_cv_scores_rank_together(self, monkeypatch):
        # Both rubrics are out of 18, so 16 onsite ranks above 14 online.
        rows = self._rows(monkeypatch, {
            "ft": {"user_id": "ft", "username": "a", "status": ap.S_SUBMITTED, "event_ticket": "fast_track",
                   "reviews": {"r1": {"cv_rubric": rubric(16, fast_tracked=True), "cv_score": 16}}},
            "std": {"user_id": "std", "username": "b", "status": ap.S_SUBMITTED,
                    "reviews": {"r1": {"cv_rubric": rubric(14), "cv_score": 14}}},
        })
        assert [r["user_id"] for r in rows] == ["ft", "std"]

    def test_the_page_carries_what_the_ranking_and_unreviewed_view_need(self, monkeypatch):
        _flow_db(monkeypatch, applications={
            "done": {"user_id": "done", "username": "a", "status": ap.S_SUBMITTED,
                     "reviews": {"r1": {"cv_rubric": rubric(12), "cv_score": 12}}},
            "half": {"user_id": "half", "username": "b", "status": ap.S_SUBMITTED,
                     "reviews": {"r1": {"cv_rubric": {"major": 2}, "cv_score": None}}},
            "new": {"user_id": "new", "username": "c", "status": ap.S_SUBMITTED},
            "early": {"user_id": "early", "username": "d", "status": ap.S_CV},
        })
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, User(id="r1", username="al", is_admin=True))).body.decode()
        import re

        def attrs(uid):
            m = re.search(r'<tr class="apa-item"[^>]*data-uid="%s"[^>]*>' % uid, html, re.S)
            return m.group(0)
        assert 'data-cv="6.67"' in attrs("done") and 'data-unreviewed="0"' in attrs("done")
        assert 'data-cv=""' in attrs("half") and 'data-unreviewed="1"' in attrs("half")   # unfinished counts as unreviewed
        assert 'data-unreviewed="1"' in attrs("new")
        assert 'data-unreviewed="0"' in attrs("early")   # nothing to review yet
        assert 'id="apaUnreviewed"' in html and "All unreviewed" in html


def test_export_wraps_the_written_answers(monkeypatch):
    """Long answers wrap within their column in the spreadsheet rather than
    running on as a single line."""
    from openpyxl import load_workbook
    _flow_db(monkeypatch, applications={"u1": {
        "user_id": "u1", "username": "jo", "programme": mb.M_QUANT_ANALYST, "status": ap.S_SUBMITTED,
        "oa": {"motivation": {"text": "word " * 200}, "estimation": {"text": "$$N = 40000 \\\\times 0.6$$ " * 20}}}})
    wb = load_workbook(_read_streaming(asyncio.run(
        ap.export_applications(User(id="admin1", username="root", is_admin=True)))))
    ws = wb.active
    headers = [c.value for c in ws[1]]
    for name in ("Motivation text", "Estimation text", "Reviewer notes"):
        cell = ws.cell(row=2, column=headers.index(name) + 1)
        assert cell.alignment.wrap_text is True, name
    assert ws.cell(row=2, column=headers.index("Username") + 1).alignment.wrap_text is not True


def test_the_interviewer_is_copied_on_the_scheduled_email(monkeypatch):
    """One email, to the candidate with the interviewer copied in, carrying
    each other's contact: nobody has to confirm anything."""
    _, sent, _ = _flow_db(
        monkeypatch,
        applications={"u1": {"user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
                             "oxford_email": "jo@merton.ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP,
                             "status": ap.S_SHORTLISTED}},
        users={"qa1": {"username": "priya", "full_name": "Priya Patel", "email": "priya@gmail.com",
                       "membership": mb.M_QUANT_ANALYST}},
    )
    asyncio.run(ap.schedule_interview(
        "u1", ap.ScheduleInterview(interviewer_id="qa1", when=dt.datetime(2026, 10, 2, 8, 30, tzinfo=dt.timezone.utc)),
        User(id="qa1", username="priya")))
    assert len(sent) == 1
    assert sent[0]["to"] == "jo@merton.ox.ac.uk" and sent[0]["cc"] == "priya@gmail.com"
    body = sent[0]["body_html"]
    assert "Interviewer:</strong> Priya Patel" in body and "priya@gmail.com" in body
    assert "Candidate:</strong> Jo Bloggs" in body and "jo@merton.ox.ac.uk" in body


def test_confirming_the_membership_password_keeps_the_rest_of_the_form():
    """Confirming the analyst password saves the typed name, year and club
    along with the membership, so the reload that follows doesn't wipe them."""
    from pathlib import Path
    html = (Path(ap.__file__).parent / "templates" / "profile.html").read_text()
    confirm = html[html.index("async function confirmPassword()"):html.index("async function saveProfile()")]
    assert "...formFields()" in confirm and "membership: pendingTrack" in confirm
    assert "full_name: document.getElementById('fullName')" in html[html.index("function formFields()"):]


class TestAutomaticShortlist:
    """Candidates meeting an automatic criterion go straight to interview
    without a CV score."""

    def _patch(self, monkeypatch, **extra):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": mb.M_QUANT_ANALYST, "status": ap.S_SUBMITTED, **extra}})
        return fake_db, sent

    def _auto(self, reason, note=""):
        return asyncio.run(ap.decide("u1", ap.Decision(decision="auto_shortlist", reason=reason, note=note),
                                     User(id="r1", username="priya")))

    def test_the_three_criteria(self):
        assert set(ap.AUTO_SHORTLIST_REASONS) == {"prelims_top5", "olympiad_medal", "finance_internship"}

    def test_shortlists_without_a_score_and_records_why(self, monkeypatch):
        fake_db, sent = self._patch(monkeypatch)
        result = self._auto("olympiad_medal", "IPhO silver 2024")
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert result["status"] == ap.S_SHORTLISTED and stored["shortlisted_by"] == "priya"
        assert stored["auto_shortlist"]["reason"] == "olympiad_medal"
        assert stored["auto_shortlist"]["details"] == "IPhO silver 2024"
        assert "reviews" not in stored or not stored["reviews"]
        assert len(sent) == 1 and "shortlisted" in sent[0]["subject"]

    def test_a_criterion_is_required(self, monkeypatch):
        self._patch(monkeypatch)
        with pytest.raises(HTTPException):
            self._auto(None)
        with pytest.raises(HTTPException):
            self._auto("seemed_nice")

    def test_an_internship_needs_its_details_noted(self, monkeypatch):
        self._patch(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._auto("finance_internship", "  ")
        assert "firm" in exc.value.detail
        assert self._auto("finance_internship", "Example Capital, QR intern, 10 weeks")["status"] == ap.S_SHORTLISTED

    def test_only_from_submitted(self, monkeypatch):
        self._patch(monkeypatch, status=ap.S_SHORTLISTED)
        with pytest.raises(HTTPException):
            self._auto("prelims_top5")

    def test_the_page_shows_it_and_it_never_counts_as_unreviewed(self, monkeypatch):
        _flow_db(monkeypatch, applications={
            "a": {"user_id": "a", "username": "a", "status": ap.S_SHORTLISTED,
                  "auto_shortlist": {"reason": "prelims_top5", "label": ap.AUTO_SHORTLIST_REASONS["prelims_top5"],
                                     "details": "", "by": "priya"}},
            "ft": {"user_id": "ft", "username": "f", "status": ap.S_SUBMITTED, "event_ticket": "fast_track"},
            "s": {"user_id": "s", "username": "s", "status": ap.S_SUBMITTED},
        })
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, User(id="r1", username="al", is_admin=True))).body.decode()

        def row(uid):
            return re.search(r'<tr class="apa-item"[^>]*data-uid="%s"[^>]*>' % uid, html, re.S).group(0)
        assert 'data-unreviewed="0"' in row("a") and "auto-shortlisted" in html
        assert "Automatically shortlisted by priya" in html
        assert 'data-stage="fasttrack"' in row("ft") and 'data-stage="screen"' in row("s")
        assert 'data-stage="fasttrack">Fast-Track' in html
        assert "autoShortlist(&#34;s&#34;)" in html and "Score onsite CV" in html


def test_the_scoring_guide_has_both_cv_rubrics_and_the_auto_shortlist_criteria(monkeypatch):
    from starlette.requests import Request
    request = Request({"type": "http", "method": "GET", "path": "/apply/admin/interview-guide", "headers": [],
                       "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
    html = asyncio.run(ap.interview_guide(request, User(id="r1", username="al"))).body.decode()
    assert "CV round (18 points)" in html and "Online CV" in html and "Onsite CV (Fast-Track)" in html
    assert "Response to quick interview question" in html and "top 10% of year" in html
    for label in ap.AUTO_SHORTLIST_REASONS.values():
        assert label in html
    assert "Interview rubric (15 points + CV penalty)" in html


class TestRealNamesNotUsernames:
    """The review page, export and emails show people's names, not their
    account usernames."""

    def _setup(self, monkeypatch, app_extra=None):
        return _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "username": "Haole", "full_name": "", "status": ap.S_SUBMITTED,
                                 "oxford_email": "tu.le@pmb.ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP,
                                 "shortlisted_by": "yansnow615",
                                 "reviews": {"r1": {"reviewer_name": "yansnow615", "note": "Test"}},
                                 **(app_extra or {})}},
            users={"u1": {"username": "Haole", "full_name": "Tu Le"},
                   "r1": {"username": "yansnow615", "full_name": "Snow Yan"}},
        )

    def test_the_review_rows_use_profile_names(self, monkeypatch):
        self._setup(monkeypatch)
        row = asyncio.run(ap._ranked_rows(viewer_id="r1"))[0]
        assert row["full_name"] == "Tu Le"
        assert row["review"]["entries"][0]["reviewer_name"] == "Snow Yan"
        assert row["shortlisted_by"] == "Snow Yan"

    def test_someone_with_no_profile_name_keeps_their_username(self, monkeypatch):
        fake_db, _, _ = self._setup(monkeypatch)
        fake_db.collections["users"]["r1"]["full_name"] = ""
        row = asyncio.run(ap._ranked_rows(viewer_id="r1"))[0]
        assert row["review"]["entries"][0]["reviewer_name"] == "yansnow615"

    def test_emails_greet_by_profile_name_when_the_application_has_none(self, monkeypatch):
        _, sent, _ = self._setup(monkeypatch)
        asyncio.run(ap.decide("u1", ap.Decision(decision="reject"), User(id="r1", username="yansnow615")))
        assert "Hi Tu Le," in sent[0]["body_html"] and "Haole" not in sent[0]["body_html"]


class TestAssessmentIntegrityFlags:
    """Pasting, leaving the page, copying the question, being out of full
    screen and screenshot keys are each counted for the reviewer."""

    def _patch(self, monkeypatch, status=ap.S_OA_ACTIVE):
        fake_db, _, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "status": status, "flags": {"paste": 0, "left_page": 0}}})
        return fake_db

    @pytest.mark.parametrize("kind", ["paste", "left_page", "copy", "not_fullscreen", "screenshot"])
    def test_each_kind_is_counted(self, monkeypatch, kind):
        fake_db = self._patch(monkeypatch)
        user = User(id="u1", username="jo")
        asyncio.run(ap.flag(ap.FlagEvent(kind=kind), user))
        asyncio.run(ap.flag(ap.FlagEvent(kind=kind), user))
        assert fake_db.collections[ap.COLLECTION]["u1"]["flags"][kind] == 2

    def test_an_unknown_kind_is_refused(self, monkeypatch):
        self._patch(monkeypatch)
        with pytest.raises(HTTPException):
            asyncio.run(ap.flag(ap.FlagEvent(kind="sneeze"), User(id="u1", username="jo")))

    def test_nothing_is_counted_outside_the_assessment(self, monkeypatch):
        fake_db = self._patch(monkeypatch, status=ap.S_SUBMITTED)
        asyncio.run(ap.flag(ap.FlagEvent(kind="copy"), User(id="u1", username="jo")))
        assert "copy" not in fake_db.collections[ap.COLLECTION]["u1"]["flags"]

    def test_the_page_wires_them_up(self):
        from pathlib import Path
        js = (Path(ap.__file__).parent / "static" / "apply.js").read_text()
        for needle in ('recordFlag("not_fullscreen")', 'recordFlag("copy")', 'recordFlag("screenshot")',
                       'recordFlag("left_page")', "enterFullscreen();", 'addEventListener("copy", onCopy)'):
            assert needle in js, needle
        css = (Path(ap.__file__).parent / "templates" / "apply.html").read_text()
        assert "body.oa-live .apl-q-prompt { user-select: none;" in css and "@media print" in css


def test_the_review_card_shows_every_integrity_flag(monkeypatch):
    _flow_db(monkeypatch, applications={"u1": {
        "user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED,
        "flags": {"paste": 2, "left_page": 1, "copy": 3, "not_fullscreen": 1, "screenshot": 1}}})
    from starlette.requests import Request
    request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                       "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
    html = asyncio.run(ap.admin_applications(request, User(id="r1", username="al", is_admin=True))).body.decode()
    for text in ("2 paste attempts", "left the page 1x", "3 copy attempts", "out of full screen 1x",
                 "1 screenshot attempt"):
        assert text in html, text
    assert "built-in method" not in html


class TestOxfordEmailProof:
    """An Oxford email typed on the application (rather than the account's
    own verified email) has to be proven with a code before anything else."""

    def _start(self, monkeypatch, account_email="someone@gmail.com", oxford="jo@merton.ox.ac.uk"):
        fake_db, sent, _ = _flow_db(monkeypatch, users={"u1": {
            "username": "jo", "email": account_email, "membership": mb.M_PUBLIC, "cv_blob_path": "cvs/u1.pdf"}})
        user = User(id="u1", username="jo")
        result = asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, 
            programme=mb.M_QUANT_BOOTCAMP, oxford_email=oxford, confirms_oxford_student=True), user))
        return fake_db, sent, user, result

    def _code(self, sent):
        assert not re.search(r"\d{6}", sent[-1]["subject"])          # never in the subject (or the logs)
        return re.search(r">(\d{6})</p>", sent[-1]["body_html"]).group(1)

    def test_a_typed_oxford_email_gets_a_code_and_blocks_the_next_steps(self, monkeypatch):
        fake_db, sent, user, result = self._start(monkeypatch)
        assert result["needs_email_code"] is True
        assert sent[-1]["to"] == "jo@merton.ox.ac.uk"
        assert asyncio.run(ap.state(user))["needs_email_code"] is True
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), user))
        assert "code" in exc.value.detail
        with pytest.raises(HTTPException):
            asyncio.run(ap.confirm_cv(ap.ConfirmCv(first_name="J", last_name="B", college="Merton",
                                                   degree="Maths", year_of_study="1st year"), user))

    def test_the_right_code_unlocks_it(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        asyncio.run(ap.verify_email(ap.EmailCode(code=self._code(sent)), user))
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["oxford_email_verified"] is True and "oxford_email_check" not in stored
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), user))

    def test_wrong_codes_run_out(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        right = self._code(sent)
        wrong = "000000" if right != "000000" else "111111"
        for _ in range(ap.EMAIL_CODE_MAX_TRIES):
            with pytest.raises(HTTPException):
                asyncio.run(ap.verify_email(ap.EmailCode(code=wrong), user))
        with pytest.raises(HTTPException) as exc:   # even the right one now needs a fresh code
            asyncio.run(ap.verify_email(ap.EmailCode(code=right), user))
        assert "new one" in exc.value.detail

    def test_an_expired_code_is_refused(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        for c in fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]["codes"]:
            c["expires_at"] = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.verify_email(ap.EmailCode(code=self._code(sent)), user))
        assert "expired" in exc.value.detail

    def test_a_record_from_before_the_codes_list_still_works(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        check = fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]
        old = check["codes"][-1]
        fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"] = {
            "hash": old["hash"], "expires_at": old["expires_at"], "sent_at": check["sent_at"], "tries": 0}
        asyncio.run(ap.verify_email(ap.EmailCode(code=self._code(sent)), user))
        assert fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_verified"] is True

    def _resend(self, fake_db, user):
        fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]["sent_at"] = \
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=2)
        asyncio.run(ap.resend_email_code(user))

    def test_an_earlier_code_still_works_after_a_resend(self, monkeypatch):
        # Oxford's filter delivers late: the first code lands after the
        # second was asked for. Either one gets them through.
        fake_db, sent, user, _ = self._start(monkeypatch)
        first = self._code(sent)
        self._resend(fake_db, user)
        self._resend(fake_db, user)
        assert len(sent) == 3 and self._code(sent) != first
        stored = fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]
        assert stored["sends"] == 3 and len(stored["codes"]) == 3
        asyncio.run(ap.verify_email(ap.EmailCode(code=first), user))
        assert fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_verified"] is True

    def test_only_the_last_few_codes_are_kept(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        first = self._code(sent)
        for _ in range(ap.EMAIL_CODE_KEEP):
            self._resend(fake_db, user)
        assert len(fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]["codes"]) == ap.EMAIL_CODE_KEEP
        with pytest.raises(HTTPException):
            asyncio.run(ap.verify_email(ap.EmailCode(code=first), user))

    def test_codes_for_an_old_address_die_with_it(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        first = self._code(sent)
        asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True,
            programme=mb.M_QUANT_BOOTCAMP, oxford_email="jo@keble.ox.ac.uk", confirms_oxford_student=True), user))
        stored = fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]
        assert stored["to"] == "jo@keble.ox.ac.uk" and stored["sends"] == 1 and len(stored["codes"]) == 1
        with pytest.raises(HTTPException):
            asyncio.run(ap.verify_email(ap.EmailCode(code=first), user))

    def test_resend_too_soon_says_how_long_and_that_old_codes_work(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.resend_email_code(user))
        assert re.search(r"Wait \d+s", exc.value.detail) and "still work" in exc.value.detail

    def test_resend_is_limited_to_one_a_minute(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        with pytest.raises(HTTPException):
            asyncio.run(ap.resend_email_code(user))
        fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_check"]["sent_at"] = \
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=2)
        asyncio.run(ap.resend_email_code(user))
        assert len(sent) == 2

    def test_the_accounts_own_verified_oxford_email_needs_no_code(self, monkeypatch):
        fake_db, sent, user, result = self._start(monkeypatch, account_email="jo@merton.ox.ac.uk", oxford=None)
        assert result["needs_email_code"] is False and sent == []
        assert fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_verified"] is True

    def test_changing_the_address_sends_a_new_code_there(self, monkeypatch):
        fake_db, sent, user, _ = self._start(monkeypatch)
        asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True, 
            programme=mb.M_QUANT_BOOTCAMP, oxford_email="jo@keble.ox.ac.uk", confirms_oxford_student=True), user))
        assert sent[-1]["to"] == "jo@keble.ox.ac.uk"
        assert fake_db.collections[ap.COLLECTION]["u1"]["oxford_email_verified"] is False

    def test_existing_applications_are_left_as_they_were(self, monkeypatch):
        _flow_db(monkeypatch, applications={"u1": {"user_id": "u1", "status": ap.S_CV,
                                                    "oxford_email": "x@lol.ox.ac.uk"}})
        user = User(id="u1", username="jo")
        assert asyncio.run(ap.state(user))["needs_email_code"] is False
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), user))


class TestBulkEmail:
    """The admin page's "Email applicants": one message, each chosen
    applicant their own copy, greeted by name, from addresses on file."""

    ADMIN = User(id="admin1", username="root", is_admin=True)

    def _apps(self):
        return {
            "u1": {"user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "first_name": "Jo",
                   "oxford_email": "jo@merton.ox.ac.uk", "status": ap.S_CV},
            "u2": {"user_id": "u2", "username": "sam", "full_name": "Sam Smith",
                   "email": "sam@example.com", "status": ap.S_SUBMITTED},
            "u3": {"user_id": "u3", "username": "dup", "full_name": "Dup",
                   "oxford_email": "JO@merton.ox.ac.uk", "status": ap.S_CV},
            "u4": {"user_id": "u4", "username": "nomail", "status": ap.S_CV},
        }

    def _send(self, monkeypatch, ids, message="Hi {first_name},\n\nLine one\nline two", button=True):
        fake_db, sent, _ = _flow_db(monkeypatch, applications=self._apps())
        result = asyncio.run(ap.email_applicants(
            ap.BulkEmail(user_ids=ids, subject="  Deadline   Friday ", message=message, button=button), self.ADMIN))
        return fake_db, sent, result

    def test_each_person_gets_their_own_copy_by_name(self, monkeypatch):
        fake_db, sent, result = self._send(monkeypatch, ["u1", "u2"])
        assert result["sent"] == 2 and result["failed"] == [] and result["skipped"] == []
        by_to = {m["to"]: m for m in sent}
        assert set(by_to) == {"jo@merton.ox.ac.uk", "sam@example.com"}   # the Oxford email first
        assert by_to["jo@merton.ox.ac.uk"]["subject"] == "Deadline Friday"
        assert "<p>Hi Jo,</p><p>Line one<br>line two</p>" in by_to["jo@merton.ox.ac.uk"]["body_html"]
        assert "Hi Sam," in by_to["sam@example.com"]["body_html"]
        assert fake_db.collections[ap.COLLECTION]["u1"]["last_emailed_subject"] == "Deadline Friday"
        log = list(fake_db.collections[ap.BULK_EMAIL_LOG].values())
        assert len(log) == 1 and log[0]["sent"] == 2 and log[0]["sent_by"] == "root"

    def test_duplicates_and_missing_addresses(self, monkeypatch):
        _, sent, result = self._send(monkeypatch, ["u1", "u1", "u3", "u4", "ghost"])
        assert [m["to"] for m in sent] == ["jo@merton.ox.ac.uk"]
        assert sorted(result["skipped"]) == ["ghost", "nomail"]

    def test_the_message_is_escaped(self, monkeypatch):
        _, sent, _ = self._send(monkeypatch, ["u1"], message="<script>x</script> {name}")
        body = sent[0]["body_html"]
        assert "<script>" not in body and "&lt;script&gt;" in body and "Jo Bloggs" in body

    def test_needs_recipients_subject_and_message(self, monkeypatch):
        _flow_db(monkeypatch, applications=self._apps())
        for req in (ap.BulkEmail(user_ids=[], subject="s", message="m"),
                    ap.BulkEmail(user_ids=["u1"], subject=" ", message="m"),
                    ap.BulkEmail(user_ids=["u1"], subject="s", message=" ")):
            with pytest.raises(HTTPException):
                asyncio.run(ap.email_applicants(req, self.ADMIN))

    def test_the_review_page_offers_it_to_admins_with_the_cv_from_the_profile(self, monkeypatch):
        _flow_db(monkeypatch, applications=self._apps(),
                 users={"u1": {"username": "jo", "cv_blob_path": "cvs/u1.pdf"}})
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, self.ADMIN)).body.decode()
        import json
        import re
        rows = json.loads(re.search(r'id="mailRows">(.*?)</script>', html, re.S).group(1))
        by_id = {r["id"]: r for r in rows}
        assert by_id["u1"]["cv"] is True            # uploaded, never confirmed: still on file
        assert by_id["u4"]["cv"] is False
        assert 'onclick="openMailer()"' in html
        reviewer = asyncio.run(ap.admin_applications(request, User(id="r1", username="rev"))).body.decode()
        assert 'onclick="openMailer()"' not in reviewer and 'id="mailRows"' not in reviewer


def test_the_review_page_can_put_year_1_first_and_count_by_year(monkeypatch):
    _flow_db(monkeypatch, applications={
        "u1": {"user_id": "u1", "username": "fresh", "status": ap.S_SUBMITTED, "year_of_study": "1st year"},
        "u2": {"user_id": "u2", "username": "older", "status": ap.S_SUBMITTED, "year_of_study": "Master's"},
        "u3": {"user_id": "u3", "username": "new", "status": ap.S_CV},
    })
    from starlette.requests import Request
    request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                       "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
    html = asyncio.run(ap.admin_applications(request, User(id="admin1", username="root", is_admin=True))).body.decode()
    import re
    marks = dict(re.findall(r'<tr class="apa-item"[^>]*?data-uid="(\w+)"[^>]*?data-year1="(\d?)"', html, re.S))
    assert marks == {"u1": "1", "u2": "0", "u3": ""}
    assert 'id="apaYear1"' in html and 'id="apaYearCount"' in html
    assert "fresh · 1st year" in html


class TestBothAddresses:
    """Applicant emails go to the Oxford email and the sign-in email when
    they differ, and to one address when they're the same or only one is on
    file. The Oxford-email code goes only to the address being proven."""

    def test_addresses(self):
        to = lambda a: asyncio.run(ap._applicant_to(a))
        both = {"oxford_email": "jo@merton.ox.ac.uk", "email": "jo@gmail.com"}
        assert to(both) == "jo@merton.ox.ac.uk, jo@gmail.com"
        assert to({"oxford_email": "Jo@Merton.ox.ac.uk", "email": "jo@merton.ox.ac.uk"}) == "Jo@Merton.ox.ac.uk"
        assert to({"email": "jo@merton.ox.ac.uk"}) == "jo@merton.ox.ac.uk"
        assert to({"oxford_email": "jo@merton.ox.ac.uk", "email": ""}) == "jo@merton.ox.ac.uk"
        assert to({}) == ""

    def test_reminder_and_bulk_email_reach_both(self, monkeypatch):
        apps = {"u1": {"user_id": "u1", "username": "jo", "status": ap.S_CV,
                       "oxford_email": "jo@merton.ox.ac.uk", "email": "jo@gmail.com"}}
        _, sent, _ = _flow_db(monkeypatch, applications=apps)
        admin = User(id="admin1", username="root", is_admin=True)
        asyncio.run(ap.remind("u1", ap.RemindRequest(), admin))
        asyncio.run(ap.email_applicants(ap.BulkEmail(user_ids=["u1"], subject="s", message="m"), admin))
        assert [m["to"] for m in sent] == ["jo@merton.ox.ac.uk, jo@gmail.com"] * 2

    def test_the_interviewer_is_not_copied_on_their_own_address(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch)
        application = {"user_id": "u1", "full_name": "Jo", "programme": mb.M_QUANT_ANALYST,
                       "oxford_email": "jo@merton.ox.ac.uk", "email": "priya@ox.ac.uk"}
        interview = {"interviewer_name": "Priya", "interviewer_email": "Priya@ox.ac.uk",
                     "when": dt.datetime(2026, 10, 5, 9, tzinfo=dt.timezone.utc)}
        asyncio.run(ap._send_interview_scheduled_email(application, interview))
        assert sent[0]["cc"] is None

    def test_the_oxford_email_code_only_goes_to_the_oxford_email(self, monkeypatch):
        _, sent, _ = _flow_db(monkeypatch)
        application = {"user_id": "u1", "oxford_email": "jo@merton.ox.ac.uk", "email": "jo@gmail.com"}
        asyncio.run(ap._send_email_code(application))
        assert sent[0]["to"] == "jo@merton.ox.ac.uk"


def test_the_event_invite_goes_to_both_addresses(monkeypatch):
    from app import outreach
    starts = dt.datetime(2026, 10, 8, 17, tzinfo=dt.timezone.utc)
    _, sent, _ = _flow_db(
        monkeypatch,
        applications={"u1": {"oxford_email": "jo@merton.ox.ac.uk"}},
        events={outreach.OUTREACH_EVENT_ID: {"title": "Quant Outreach", "starts_at": starts,
                                             "ends_at": starts + dt.timedelta(hours=1)}})
    captured = {}

    async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None):
        captured.update(to=to, ics=ics)
        return True
    monkeypatch.setattr(outreach.mailer, "send_email", fake_send)
    asyncio.run(outreach.send_signup_invite("u1", "jo", {"email": "jo@gmail.com"}, "general"))
    assert captured["to"] == "jo@merton.ox.ac.uk, jo@gmail.com"
    assert b"jo@merton.ox.ac.uk" in captured["ics"] and b"jo@gmail.com" not in captured["ics"]


class TestEmailPreferences:
    """Profile > Email preferences: every address is ticked by default;
    unticked ones stop getting application and event emails; at least one
    stays ticked."""

    def _setup(self, monkeypatch, opt_out=None):
        from app import me
        users = {"u1": {"username": "jo", "email": "jo@gmail.com", **({"email_opt_out": opt_out} if opt_out else {})}}
        apps = {"u1": {"user_id": "u1", "username": "jo", "status": ap.S_CV,
                       "oxford_email": "jo@merton.ox.ac.uk", "email": "jo@gmail.com"}}
        fake_db, sent, _ = _flow_db(monkeypatch, applications=apps, users=users)
        monkeypatch.setattr(me.db_module, "db", fake_db)
        return me, fake_db, sent, User(id="u1", username="jo")

    def test_both_ticked_by_default(self, monkeypatch):
        me, _, _, user = self._setup(monkeypatch)
        prefs = asyncio.run(me.get_my_profile(user))["email_addresses"]
        assert [(p["address"], p["enabled"]) for p in prefs] == [
            ("jo@merton.ox.ac.uk", True), ("jo@gmail.com", True)]

    def test_unticking_stops_emails_there_and_ticking_brings_them_back(self, monkeypatch):
        me, fake_db, sent, user = self._setup(monkeypatch)
        admin = User(id="admin1", username="root", is_admin=True)
        asyncio.run(me.set_email_preference(me.EmailPreference(address="JO@gmail.com", enabled=False), user))
        assert fake_db.collections["users"]["u1"]["email_opt_out"] == ["jo@gmail.com"]
        asyncio.run(ap.remind("u1", ap.RemindRequest(), admin))
        assert sent[-1]["to"] == "jo@merton.ox.ac.uk"
        asyncio.run(me.set_email_preference(me.EmailPreference(address="jo@gmail.com", enabled=True), user))
        asyncio.run(ap.remind("u1", ap.RemindRequest(), admin))
        assert sent[-1]["to"] == "jo@merton.ox.ac.uk, jo@gmail.com"

    def test_at_least_one_stays_ticked(self, monkeypatch):
        me, _, _, user = self._setup(monkeypatch, opt_out=["jo@gmail.com"])
        with pytest.raises(HTTPException) as exc:
            asyncio.run(me.set_email_preference(me.EmailPreference(address="jo@merton.ox.ac.uk", enabled=False), user))
        assert "at least one" in exc.value.detail

    def test_only_your_own_addresses(self, monkeypatch):
        me, _, _, user = self._setup(monkeypatch)
        with pytest.raises(HTTPException):
            asyncio.run(me.set_email_preference(me.EmailPreference(address="x@evil.com", enabled=False), user))

    def test_if_every_address_ends_up_unticked_they_still_hear_from_us(self):
        from app import mailer
        assert mailer.apply_preferences(["a@ox.ac.uk", "b@x.com"], ["A@ox.ac.uk", "b@x.com"]) == ["a@ox.ac.uk", "b@x.com"]
        assert mailer.apply_preferences(["a@ox.ac.uk", "b@x.com"], ["b@x.com"]) == ["a@ox.ac.uk"]

    def test_the_event_invite_follows_it(self, monkeypatch):
        from app import outreach
        starts = dt.datetime(2026, 10, 8, 17, tzinfo=dt.timezone.utc)
        _flow_db(monkeypatch, applications={"u1": {"oxford_email": "jo@merton.ox.ac.uk"}},
                 events={outreach.OUTREACH_EVENT_ID: {"starts_at": starts, "ends_at": starts + dt.timedelta(hours=1)}})
        captured = {}

        async def fake_send(to, subject, title, body_html, cta_label=None, cta_url=None, ics=None, cc=None):
            captured.update(to=to)
            return True
        monkeypatch.setattr(outreach.mailer, "send_email", fake_send)
        asyncio.run(outreach.send_signup_invite(
            "u1", "jo", {"email": "jo@gmail.com", "email_opt_out": ["jo@merton.ox.ac.uk"]}, "general"))
        assert captured["to"] == "jo@gmail.com"


class TestDeleteFreesFastTrack:
    ADMIN = User(id="admin1", username="root", is_admin=True)

    def test_deleting_an_application_frees_its_fast_track_place(self, monkeypatch):
        from app import outreach
        key = f"{outreach.OUTREACH_EVENT_ID}_u1"
        fake_db, _, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "status": ap.S_SUBMITTED, "event_ticket": "fast_track"}},
            signups={key: {"user_id": "u1", "ticket": "fast_track", "status": "confirmed"}})
        assert "u1" in asyncio.run(outreach.fast_track_holders())
        result = asyncio.run(ap.delete_application("u1", self.ADMIN))
        assert result["fast_track_released"] is True
        assert "u1" not in fake_db.collections[ap.COLLECTION]
        assert fake_db.collections["event_signups"][key]["ticket"] == "general"   # still coming
        assert "u1" not in asyncio.run(outreach.fast_track_holders())

    def test_general_attendance_is_left_alone(self, monkeypatch):
        from app import outreach
        key = f"{outreach.OUTREACH_EVENT_ID}_u1"
        fake_db, _, _ = _flow_db(
            monkeypatch,
            applications={"u1": {"user_id": "u1", "status": ap.S_CV}},
            signups={key: {"user_id": "u1", "ticket": "general", "status": "confirmed"}})
        assert asyncio.run(ap.delete_application("u1", self.ADMIN))["fast_track_released"] is False
        assert fake_db.collections["event_signups"][key]["ticket"] == "general"


class TestOneTrackOnly:
    """Applicants can apply to Quant or Fundamental, not both: every new
    application has to confirm that, and it's recorded."""

    def _start(self, monkeypatch, confirms, existing=None):
        fake_db, _, _ = _flow_db(monkeypatch, applications={"u1": existing} if existing else {},
                                 users={"u1": {"username": "jo", "email": "jo@merton.ox.ac.uk",
                                               "membership": mb.M_PUBLIC}})
        req = ap.StartApplication(programme=mb.M_QUANT_BOOTCAMP, confirms_oxford_student=True,
                                  confirms_one_track=confirms)
        return fake_db, lambda: asyncio.run(ap.start_application(req, User(id="u1", username="jo")))

    def test_a_new_application_needs_the_confirmation(self, monkeypatch):
        fake_db, start = self._start(monkeypatch, confirms=False)
        with pytest.raises(HTTPException) as exc:
            start()
        assert "Quant or Fundamental, not both" in exc.value.detail
        assert "u1" not in fake_db.collections[ap.COLLECTION]

    def test_it_is_recorded(self, monkeypatch):
        fake_db, start = self._start(monkeypatch, confirms=True)
        start()
        assert fake_db.collections[ap.COLLECTION]["u1"]["confirmed_one_track_at"] is not None

    def test_a_reapplication_after_a_decision_asks_again(self, monkeypatch):
        _, start = self._start(monkeypatch, confirms=False,
                               existing={"user_id": "u1", "status": ap.S_REJECTED, "programme": mb.M_QUANT_BOOTCAMP})
        with pytest.raises(HTTPException):
            start()

    def test_an_application_under_way_isnt_asked_again(self, monkeypatch):
        _, start = self._start(monkeypatch, confirms=False,
                               existing={"user_id": "u1", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
                                         "oxford_email": "jo@merton.ox.ac.uk"})
        assert start()["ok"] is True

    def test_the_form_and_faq_say_so(self):
        from pathlib import Path
        root = Path(ap.__file__).parent
        js = (root / "static" / "apply.js").read_text()
        assert 'id="confirmOneTrack"' in js and "confirms_one_track: true" in js
        assert "Quant</strong> or" in js and "not both" in js
        faq = (root / "templates" / "faq.html").read_text()
        assert "You can apply to either Quant or Fundamental, not both." in faq
        assert "welcome to apply to both" not in faq


class TestEventSignupCarriesIntoTheApplication:
    """Someone who signed up for Quant Outreach on the events page before
    applying isn't asked to pick a ticket again: the application takes their
    sign-up and goes straight to the CV and details."""

    def _setup(self, monkeypatch, ticket, applications=None, ended=False):
        from app import outreach
        key = f"{outreach.OUTREACH_EVENT_ID}_u1"
        fake_db, sent, _ = _flow_db(
            monkeypatch, applications=applications or {},
            users={"u1": {"username": "jo", "email": "jo@merton.ox.ac.uk", "membership": mb.M_PUBLIC}},
            signups={key: {"user_id": "u1", "ticket": ticket, "status": "confirmed"}})

        async def has_ended():
            return ended
        monkeypatch.setattr(outreach, "event_has_ended", has_ended)
        return fake_db

    def _start(self):
        return asyncio.run(ap.start_application(
            ap.StartApplication(programme=mb.M_QUANT_BOOTCAMP, confirms_oxford_student=True,
                                confirms_one_track=True), User(id="u1", username="jo")))

    def test_a_fast_track_signup_becomes_the_applications_ticket(self, monkeypatch):
        fake_db = self._setup(monkeypatch, "fast_track")
        self._start()
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["event_ticket"] == "fast_track" and stored["event_ticket_from_signup"] is True
        state = asyncio.run(ap.state(User(id="u1", username="jo")))
        assert state["event_ticket"] == "fast_track" and state["is_fast_tracked"] is True

    def test_and_confirming_the_cv_then_submits_it_like_any_fast_track(self, monkeypatch):
        fake_db = self._setup(monkeypatch, "fast_track")
        fake_db.collections["users"]["u1"]["cv_blob_path"] = "cvs/u1.pdf"
        self._start()
        result = asyncio.run(ap.confirm_cv(ap.ConfirmCv(
            first_name="Jo", last_name="Bloggs", college="Merton", degree="Maths", year_of_study="1st year"),
            User(id="u1", username="jo")))
        assert result["status"] == ap.S_SUBMITTED

    def test_general_attendance_is_not_carried_over(self, monkeypatch):
        # Fast-Track only: general attendance still sees the choice step.
        fake_db = self._setup(monkeypatch, "general")
        self._start()
        assert not fake_db.collections[ap.COLLECTION]["u1"].get("event_ticket")

    def test_the_programme_step_knows_about_a_held_fast_track_place(self, monkeypatch):
        self._setup(monkeypatch, "fast_track")
        state = asyncio.run(ap.state(User(id="u1", username="jo")))
        assert state["status"] == "none" and state["event_signup"] == "fast_track"

    def test_not_once_fast_track_has_been_used(self, monkeypatch):
        fake_db = self._setup(monkeypatch, "fast_track", applications={"u1": {
            "user_id": "u1", "status": ap.S_REJECTED, "programme": mb.M_QUANT_BOOTCAMP,
            "event_ticket": "fast_track"}})
        self._start()
        assert not fake_db.collections[ap.COLLECTION]["u1"].get("event_ticket")

    def test_not_after_the_event(self, monkeypatch):
        fake_db = self._setup(monkeypatch, "fast_track", ended=True)
        self._start()
        assert not fake_db.collections[ap.COLLECTION]["u1"].get("event_ticket")

    def test_someone_already_part_way_through_is_carried_over_on_their_next_visit(self, monkeypatch):
        fake_db = self._setup(monkeypatch, "fast_track", applications={"u1": {
            "user_id": "u1", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
            "oxford_email": "jo@merton.ox.ac.uk"}})
        state = asyncio.run(ap.state(User(id="u1", username="jo")))
        assert state["event_ticket"] == "fast_track"
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "fast_track"

    def test_a_ticket_already_chosen_is_left_alone(self, monkeypatch):
        fake_db = self._setup(monkeypatch, "fast_track", applications={"u1": {
            "user_id": "u1", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
            "oxford_email": "jo@merton.ox.ac.uk", "event_ticket": "none"}})
        asyncio.run(ap.state(User(id="u1", username="jo")))
        assert fake_db.collections[ap.COLLECTION]["u1"]["event_ticket"] == "none"


def test_the_review_page_closes_out_an_assessment_whose_time_ran_out(monkeypatch):
    """Someone who started the assessment and walked away shows as submitted
    once their time is up, not "sitting now" forever."""
    stale = make_app(started_seconds_ago=3 * 24 * 3600)
    stale.update({"user_id": "u1", "oxford_email": "jo@merton.ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP})
    live = make_app(started_seconds_ago=30)
    live.update({"user_id": "u2", "username": "live", "oxford_email": "x@merton.ox.ac.uk"})
    fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": stale, "u2": live})
    rows = {r["user_id"]: r for r in asyncio.run(ap._ranked_rows(viewer_id="r1"))}
    assert rows["u1"]["status"] == ap.S_SUBMITTED
    assert fake_db.collections[ap.COLLECTION]["u1"]["status"] == ap.S_SUBMITTED
    assert rows["u2"]["status"] == ap.S_OA_ACTIVE           # still within time: left alone
    assert [m["to"] for m in sent] == ["jo@merton.ox.ac.uk"]   # the usual confirmation, once
    asyncio.run(ap._ranked_rows(viewer_id="r1"))
    assert len(sent) == 1


def test_the_review_page_can_list_bootcamp_or_analyst_first(monkeypatch):
    _flow_db(monkeypatch, applications={
        "u1": {"user_id": "u1", "username": "boot", "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_BOOTCAMP},
        "u2": {"user_id": "u2", "username": "ana", "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST},
    })
    from starlette.requests import Request
    request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                       "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
    html = asyncio.run(ap.admin_applications(request, User(id="admin1", username="root", is_admin=True))).body.decode()
    import re
    tracks = dict(re.findall(r'<tr class="apa-item"[^>]*?data-uid="(\w+)"[^>]*?data-track="(\w+)"', html, re.S))
    assert tracks == {"u1": "bootcamp", "u2": "analyst"}
    assert 'id="apaTrackOrder"' in html and ">Bootcamp first</button>" in html
    assert "analystFirst" in html          # remembered with the rest of the view


class TestMoveToBootcamp:
    """A reviewer moves an Analyst applicant to the matching Bootcamp: only
    the programme changes, the applicant is emailed, and the card says so."""

    def _setup(self, monkeypatch, status=ap.S_SUBMITTED, programme=mb.M_QUANT_ANALYST, membership=None, **extra):
        users = {"u1": {"membership": membership}} if membership else {}
        fake_db, sent, _ = _flow_db(monkeypatch, users=users, applications={"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
            "email": "jo@example.com", "oxford_email": "jo@merton.ox.ac.uk",
            "programme": programme, "status": status,
            "reviews": {"r9": {"reviewer_name": "al", "cv_rubric": rubric(12), "cv_score": 12}}, **extra}})
        return fake_db, sent

    def _move(self, who=None):
        return asyncio.run(ap.move_to_bootcamp("u1", who or User(id="r1", username="priya")))

    def test_an_analyst_reviewer_moves_them_and_everything_else_carries_over(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch, status=ap.S_SHORTLISTED)
        assert self._move() == {"ok": True, "programme": mb.M_QUANT_BOOTCAMP}
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["programme"] == mb.M_QUANT_BOOTCAMP
        assert stored["status"] == ap.S_SHORTLISTED
        assert stored["reviews"]["r9"]["cv_score"] == 12
        moved = stored["moved_to_bootcamp"]
        assert (moved["from"], moved["to"], moved["by"]) == (mb.M_QUANT_ANALYST, mb.M_QUANT_BOOTCAMP, "priya")

    def test_the_applicant_is_emailed_at_both_addresses(self, monkeypatch):
        _, sent = self._setup(monkeypatch)
        self._move()
        assert len(sent) == 1
        assert sent[0]["to"] == "jo@merton.ox.ac.uk, jo@example.com"
        assert sent[0]["subject"] == "Alpha Fund: your application has moved to Quant Bootcamp"
        assert "Hi Jo Bloggs" in sent[0]["body_html"]
        assert "review it as a Quant Bootcamp application" in sent[0]["body_html"]

    def test_a_shortlisted_applicant_is_told_their_interview_stands(self, monkeypatch):
        _, sent = self._setup(monkeypatch, status=ap.S_SHORTLISTED)
        self._move()
        assert "still shortlisted for interview" in sent[0]["body_html"]

    def test_the_email_has_no_dashes(self, monkeypatch):
        for status in (ap.S_SUBMITTED, ap.S_SHORTLISTED):
            email = ap._moved_to_bootcamp_email({"full_name": "Jo", "status": status},
                                                mb.M_QUANT_ANALYST, mb.M_QUANT_BOOTCAMP)
            assert "—" not in email["body_html"] and "–" not in email["body_html"]

    @pytest.mark.parametrize("status", [ap.S_CV, ap.S_OA_ACTIVE, ap.S_ACCEPTED, ap.S_REJECTED])
    def test_only_while_undecided(self, monkeypatch, status):
        fake_db, sent = self._setup(monkeypatch, status=status)
        with pytest.raises(HTTPException):
            self._move()
        assert fake_db.collections[ap.COLLECTION]["u1"]["programme"] == mb.M_QUANT_ANALYST
        assert sent == []

    def test_a_bootcamp_application_cannot_be_moved(self, monkeypatch):
        self._setup(monkeypatch, programme=mb.M_QUANT_BOOTCAMP)
        with pytest.raises(HTTPException):
            self._move()

    def test_not_for_someone_already_in_that_bootcamp(self, monkeypatch):
        _, sent = self._setup(monkeypatch, membership=mb.M_QUANT_BOOTCAMP)
        with pytest.raises(HTTPException, match="already"):
            self._move()
        assert sent == []

    def test_moving_again_from_an_out_of_date_page_says_who_did_it(self, monkeypatch):
        """The button stayed on a page left open overnight; the second press
        got a puzzling "Only an Analyst application can be moved"."""
        fake_db, sent = self._setup(monkeypatch, status=ap.S_SHORTLISTED)
        fake_db.collections["users"]["r1"] = {"username": "priya", "full_name": "Priya Shah"}
        self._move()
        with pytest.raises(HTTPException) as e:
            self._move(User(id="r2", username="warren"))
        assert e.value.status_code == 409
        assert e.value.detail.startswith("Already moved to Quant Bootcamp by Priya Shah on ")
        assert len(sent) == 1

    def test_a_decided_application_says_what_happened(self, monkeypatch):
        self._setup(monkeypatch, status=ap.S_REJECTED, decided_by="al",
                    decided_at=dt.datetime(2026, 10, 14, 16, 57, tzinfo=dt.timezone.utc))
        with pytest.raises(HTTPException) as e:
            self._move()
        assert e.value.status_code == 409 and e.value.detail.startswith("Already rejected by al on 14 Oct, 17:57")

    def test_accepting_after_the_move_grants_bootcamp_once_confirmed(self, monkeypatch):
        fake_db, _ = self._setup(monkeypatch, status=ap.S_SHORTLISTED)
        self._move()
        asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), User(id="r1", username="priya")))
        asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="accept"), User(id="u1", username="jo")))
        assert fake_db.collections["users"]["u1"]["membership"] == mb.M_QUANT_BOOTCAMP


class TestCardComments:
    """Each card has a Comments section built from reviewers' general
    comments; the old decision note box is gone."""

    def _render(self, monkeypatch, application):
        return TestScoringView()._render(monkeypatch, {"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", **application}})

    def test_comments_show_with_who_wrote_them(self, monkeypatch):
        html = self._render(monkeypatch, {"status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST, "reviews": {
            "r1": {"reviewer_name": "priya", "note": "Strong maths, thin on markets",
                   "updated_at": dt.datetime(2026, 10, 4, 9, 30, tzinfo=dt.timezone.utc)},
            "r2": {"reviewer_name": "al", "cv_rubric": {"major": 2}},
        }})
        assert ">Comments<" in html
        assert "Strong maths, thin on markets" in html and "priya · 04 Oct, 09:30" in html
        assert "openComment(&#34;u1&#34;)" in html

    def test_no_comments_says_so(self, monkeypatch):
        html = self._render(monkeypatch, {"status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST})
        assert "No comments yet." in html

    def test_the_decision_note_box_is_gone(self, monkeypatch):
        for status in (ap.S_SUBMITTED, ap.S_SHORTLISTED):
            html = self._render(monkeypatch, {"status": status, "programme": mb.M_QUANT_ANALYST})
            assert "decision-note-" not in html and "Note for the record (optional)" not in html

    def test_an_old_decision_note_is_kept_as_a_comment(self, monkeypatch):
        html = self._render(monkeypatch, {"status": ap.S_REJECTED, "programme": mb.M_QUANT_ANALYST,
                                          "decided_by": "root", "decision_note": "Weak estimation"})
        assert "Note for the record · root" in html and "Weak estimation" in html

    def test_the_move_button_points_the_right_way_and_only_while_undecided(self, monkeypatch):
        html = self._render(monkeypatch, {"status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST})
        assert "Move to Quant Bootcamp" in html and "Move to Quant Analyst" not in html
        html = self._render(monkeypatch, {"status": ap.S_SUBMITTED, "programme": mb.M_QUANT_BOOTCAMP})
        assert "Move to Quant Analyst" in html and "Move to Quant Bootcamp" not in html
        for programme in (mb.M_QUANT_ANALYST, mb.M_QUANT_BOOTCAMP):
            html = self._render(monkeypatch, {"status": ap.S_ACCEPTED, "programme": programme})
            assert "moveProgramme('u1'" not in html

    def test_a_moved_application_is_tagged_and_noted(self, monkeypatch):
        html = self._render(monkeypatch, {"status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_BOOTCAMP,
                                          "moved_to_bootcamp": {"from": mb.M_QUANT_ANALYST, "to": mb.M_QUANT_BOOTCAMP,
                                                                "by": "priya", "at": dt.datetime(2026, 10, 5, 14, 0)}})
        assert "moved from Quant Analyst" in html
        assert "Moved from Quant Analyst to Quant Bootcamp." in html and "mention it at interview" in html


class TestShortlistAndInterviewTabs:
    """Shortlisted lists whoever has sent availability first and marks them;
    booking an interview moves a candidate to the Interview tab, and onto
    the interviewer's own My pending interviews."""

    WHEN = dt.datetime(2026, 10, 9, 14, 0, tzinfo=dt.timezone.utc)

    def _render(self, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        base = {"status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_BOOTCAMP, "shortlisted_at": now}
        return TestScoringView()._render(monkeypatch, {
            "waiting": {"user_id": "waiting", "username": "w", "full_name": "Wai Ting", **base},
            "ready": {"user_id": "ready", "username": "r", "full_name": "Ready Freddie", **base,
                      "availability": ["2026-10-09T14:00"]},
            "booked": {"user_id": "booked", "username": "b", "full_name": "Boo Ked", **base,
                       "availability": ["2026-10-09T14:00"],
                       "interview": {"interviewer_id": "admin1", "interviewer_name": "root",
                                     "status": ap.INTERVIEW_CONFIRMED, "when": self.WHEN}},
            "elsewhere": {"user_id": "elsewhere", "username": "e", "full_name": "Els Where", **base,
                          "interview": {"interviewer_id": "someone-else", "interviewer_name": "al",
                                        "status": ap.INTERVIEW_CONFIRMED, "when": self.WHEN}},
        })

    def _stage(self, html, uid):
        return re.search(r'class="apa-item" data-stage="(\w+)"\s+data-mine="(\d)"\s+data-uid="%s"' % uid, html).groups()

    def test_there_is_an_interview_tab(self, monkeypatch):
        assert 'data-stage="interview">Interview' in self._render(monkeypatch)

    def test_booking_an_interview_moves_them_to_the_interview_tab(self, monkeypatch):
        html = self._render(monkeypatch)
        assert self._stage(html, "waiting")[0] == "shortlist"
        assert self._stage(html, "ready")[0] == "shortlist"
        assert self._stage(html, "booked")[0] == "interview"
        assert self._stage(html, "elsewhere")[0] == "interview"

    def test_it_shows_under_the_interviewers_pending_interviews_only(self, monkeypatch):
        html = self._render(monkeypatch)       # rendered as admin1
        assert self._stage(html, "booked")[1] == "1"
        assert self._stage(html, "elsewhere")[1] == "0"

    def test_availability_is_flagged_for_ordering_and_marked(self, monkeypatch):
        html = self._render(monkeypatch)
        avail = dict(re.findall(r'data-uid="(\w+)"[^>]*?data-avail="(\d)"', html, re.S))
        assert avail["ready"] == "1" and avail["waiting"] == "0"
        card = lambda uid: html[html.index(f'id="a-{uid}"'):][:6000]
        assert "availability in" in card("ready")
        assert "availability in" not in card("waiting")
        assert "availability in" not in card("booked") and "interview booked" in card("booked")


class TestOneApplicationPerOxfordEmail:
    """An Oxford email already on an application belongs to that account:
    another account can't start (or switch to) an application with it."""

    def _setup(self, monkeypatch, mine=None):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={
            "gmail": {"user_id": "gmail", "oxford_email": "sant7183@ox.ac.uk", "status": ap.S_SHORTLISTED,
                      "programme": mb.M_QUANT_ANALYST},
            **({"said": mine} if mine else {}),
        }, users={"said": {"email": "x.mfe26@said.oxford.edu", "membership": mb.M_MEMBER}})

        class _FbUser:
            email = "sherrytsai1218@gmail.com"
            provider_data = [type("P", (), {"provider_id": "google.com"})()]
        monkeypatch.setattr(ap_auth.fb_auth, "get_user", lambda uid: _FbUser())
        return fake_db

    def _start(self, oxford):
        return asyncio.run(ap.start_application(ap.StartApplication(
            programme=mb.M_QUANT_ANALYST, oxford_email=oxford, confirms_one_track=True),
            User(id="said", username="SherryCai")))

    def test_a_second_account_cant_apply_with_the_same_oxford_email(self, monkeypatch):
        fake_db = self._setup(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._start("Sant7183@ox.ac.uk")
        assert exc.value.status_code == 409
        assert "Google sign-in, s************8@gmail.com" in exc.value.detail
        assert "Email me a sign-in link" in exc.value.detail
        assert "said" not in fake_db.collections[ap.COLLECTION]

    def test_the_other_accounts_email_is_only_shown_masked(self, monkeypatch):
        self._setup(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._start("sant7183@ox.ac.uk")
        assert "sherrytsai1218@gmail.com" not in exc.value.detail

    def test_switching_an_application_to_a_taken_oxford_email_is_refused(self, monkeypatch):
        fake_db = self._setup(monkeypatch, mine={"user_id": "said", "oxford_email": "x.cai@sant.ox.ac.uk",
                                                 "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP})
        with pytest.raises(HTTPException):
            self._start("sant7183@ox.ac.uk")
        assert fake_db.collections[ap.COLLECTION]["said"]["oxford_email"] == "x.cai@sant.ox.ac.uk"

    def test_a_different_oxford_email_is_fine(self, monkeypatch):
        fake_db = self._setup(monkeypatch)
        self._start("someone.else@sant.ox.ac.uk")
        assert fake_db.collections[ap.COLLECTION]["said"]["oxford_email"] == "someone.else@sant.ox.ac.uk"


class TestEmailButtonsSignIntoTheApplicationsAccount:
    """The button in an application email signs straight into the account
    the application is on and opens it, whichever inbox it's clicked from
    and whichever account the browser was on. It never creates an account."""

    def _setup(self, monkeypatch, verified=True, status=ap.S_SUBMITTED):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"gmail": {
            "user_id": "gmail", "username": "sherry", "full_name": "Sherry Cai", "email": "sherrytsai1218@gmail.com",
            "oxford_email": "sant7183@ox.ac.uk", "programme": mb.M_QUANT_ANALYST, "status": status}},
            users={"gmail": {"username": "sherry", "email": "sherrytsai1218@gmail.com"},
                   "said": {"username": "SherryCai", "email": "x.mfe26@said.oxford.edu"}})

        class _FbUser:
            email_verified, disabled = verified, False
        monkeypatch.setattr(ap_auth.fb_auth, "get_user", lambda uid: _FbUser())
        return fake_db, sent

    def _shortlist(self, monkeypatch, **kw):
        fake_db, sent = self._setup(monkeypatch, **kw)
        captured = []
        real_send = ap.mailer.send_email

        async def capture(**k):
            captured.append(k)
            return await real_send(**{x: k[x] for x in ("to", "subject", "title", "body_html")})
        monkeypatch.setattr(ap.mailer, "send_email", capture)
        asyncio.run(ap.decide("gmail", ap.Decision(decision="shortlist"), User(id="r1", username="priya")))
        return fake_db, captured

    def test_the_shortlist_button_signs_into_that_account_and_opens_the_application(self, monkeypatch):
        fake_db, mails = self._shortlist(monkeypatch)
        url = mails[0]["cta_url"]
        assert "/auth/email-link?t=" in url
        token = url.split("t=", 1)[1]
        link = fake_db.collections[ap_auth.LOGIN_LINKS][ap_auth._hash(token)]
        assert link["uid"] == "gmail" and link["next"] == "/apply"
        # Clicked in a browser signed into her other (Saïd) account:
        from starlette.requests import Request
        req = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "root_path": "",
                       "server": ("alphabook.uk", 443), "scheme": "https",
                       "headers": [(b"host", b"alphabook.uk"),
                                   (b"cookie", f"__session={ap_auth.create_token('said')}".encode())]})
        users_before = dict(fake_db.collections["users"])
        res = asyncio.run(ap_auth.confirm_email_link(req, t=token))
        assert res.status_code == 303 and res.headers["location"] == "/apply"
        session = re.search(r"__session=([^;]+)", res.headers["set-cookie"]).group(1)
        assert ap_auth.jwt.decode(session, ap_auth.SECRET_KEY, algorithms=[ap_auth.ALGORITHM])["sub"] == "gmail"
        assert fake_db.collections["users"] == users_before     # no account created

    def test_an_account_that_cant_take_a_link_gets_the_plain_page(self, monkeypatch):
        _, mails = self._shortlist(monkeypatch, verified=False)
        assert mails[0]["cta_url"] == f"{ap.BASE_URL}/apply"

    def test_reminders_bulk_emails_and_the_bootcamp_move_carry_it_too(self, monkeypatch):
        fake_db, _ = self._setup(monkeypatch, status=ap.S_CV)
        urls = []

        async def capture(**k):
            urls.append(k.get("cta_url"))
            return True
        monkeypatch.setattr(ap.mailer, "send_email", capture)
        admin = User(id="a1", username="root", is_admin=True)
        asyncio.run(ap.remind("gmail", ap.RemindRequest(), admin))
        asyncio.run(ap.email_applicants(ap.BulkEmail(user_ids=["gmail"], subject="Hi", message="Hello", button=True), admin))
        fake_db.collections[ap.COLLECTION]["gmail"]["status"] = ap.S_SUBMITTED
        asyncio.run(ap.move_to_bootcamp("gmail", User(id="r1", username="priya")))
        assert len(urls) == 3 and all("/auth/email-link?t=" in u for u in urls)


class TestShortlistedFastTrackFreesAPlace:
    """A Fast-Track place is a CV clinic seat; once shortlisted (or accepted)
    the CV round is behind them, so the place stops counting toward the cap."""

    def _db(self, monkeypatch, n_waiting, n_shortlisted):
        apps = {f"w{i}": {"user_id": f"w{i}", "event_ticket": "fast_track", "status": ap.S_SUBMITTED}
                for i in range(n_waiting)}
        apps.update({f"s{i}": {"user_id": f"s{i}", "event_ticket": "fast_track", "status": ap.S_SHORTLISTED}
                     for i in range(n_shortlisted)})
        signups = {f"quant-outreach_s{i}": {"user_id": f"s{i}", "ticket": "fast_track", "status": "confirmed"}
                   for i in range(n_shortlisted)}
        return _flow_db(monkeypatch, applications=apps, signups=signups)[0]

    def test_shortlisted_holders_dont_count(self, monkeypatch):
        from app import outreach
        self._db(monkeypatch, n_waiting=46, n_shortlisted=4)
        holders = asyncio.run(outreach.fast_track_holders())
        assert len(holders) == 46 and not any(u.startswith("s") for u in holders)

    def test_the_freed_place_can_be_claimed_at_the_cap(self, monkeypatch):
        from app import outreach
        fake_db = self._db(monkeypatch, n_waiting=outreach.FAST_TRACK_CAPACITY - 1, n_shortlisted=4)
        asyncio.run(outreach.set_ticket("newbie", "newbie", outreach.EVENT_TICKET_FAST_TRACK))
        assert fake_db.collections["event_signups"]["quant-outreach_newbie"]["ticket"] == "fast_track"
        with pytest.raises(HTTPException, match="full"):
            asyncio.run(outreach.set_ticket("late", "late", outreach.EVENT_TICKET_FAST_TRACK))

    def test_the_review_page_counts_places_without_the_shortlisted(self, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        html = TestScoringView()._render(monkeypatch, {
            "a": {"user_id": "a", "username": "a", "status": ap.S_SUBMITTED, "event_ticket": "fast_track", "created_at": now},
            "b": {"user_id": "b", "username": "b", "status": ap.S_SHORTLISTED, "event_ticket": "fast_track",
                  "created_at": now, "shortlisted_at": now},
        })
        assert "Fast-Track CV Clinic 1/50 (+1 already shortlisted, not counted)" in html
        assert "shortlisted, place freed" in html


class TestBootcampOffer:
    def _setup(self, monkeypatch, programme=mb.M_QUANT_BOOTCAMP, status=ap.S_SHORTLISTED, **extra):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "email": "jo@gmail.com",
            "oxford_email": "jo@merton.ox.ac.uk", "programme": programme, "status": status,
            "applicant_category": mb.M_PUBLIC, **extra}}, users={"u1": {"username": "jo", "membership": mb.M_PUBLIC}})

        class _FbUser:
            email_verified, disabled = True, False
        monkeypatch.setattr(ap_auth.fb_auth, "get_user", lambda uid: _FbUser())
        return fake_db, sent

    def _accept(self):
        captured = []

        async def capture(**k):
            captured.append(k)
            return True
        return captured, capture

    def test_a_bootcamp_acceptance_gets_the_offer_letter_with_a_sign_in_button(self, monkeypatch):
        self._setup(monkeypatch)
        captured, capture = self._accept()
        monkeypatch.setattr(ap.mailer, "send_email", capture)
        asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), User(id="r1", username="priya")))
        mail = captured[0]
        assert mail["subject"] == "Alpha Fund: your offer for the 2026 Quant Bootcamp Programme \U0001F389"
        assert "Hi Jo Bloggs" in mail["body_html"] and "2026 Quant Bootcamp Programme" in mail["body_html"]
        assert mail["body_html"].count("<li") == 6 and "all six sessions" in mail["body_html"]
        assert mail["cta_label"] == "Confirm your place" and "/auth/email-link?t=" in mail["cta_url"]
        assert not any(d in mail["body_html"] for d in ("—", "–"))   # house style: no dashes

    def test_an_analyst_acceptance_gets_the_analyst_letter(self, monkeypatch):
        self._setup(monkeypatch, programme=mb.M_QUANT_ANALYST)
        captured, capture = self._accept()
        monkeypatch.setattr(ap.mailer, "send_email", capture)
        asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), User(id="r1", username="priya")))
        mail = captured[0]
        assert mail["subject"] == "Alpha Fund: your offer to join as a Quant Analyst \U0001F389"
        assert "Quant Analyst, starting this term (Michaelmas 2026)" in mail["body_html"]
        assert "you can join OAF socials and events hosted by our sponsors" in mail["body_html"]
        assert "<strong>Hilary Term</strong>" in mail["body_html"] and "External pitch, end of HT (March):" in mail["body_html"]
        assert mail["cta_label"] == "Confirm your place"
        assert not any(d in mail["body_html"] for d in ("\u2014", "\u2013"))

    def test_accepting_the_place_once(self, monkeypatch):
        fake_db, _ = self._setup(monkeypatch, status=ap.S_ACCEPTED)
        jo = User(id="u1", username="jo")
        assert asyncio.run(ap.state(jo))["offer_response"] is None
        assert asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="accept"), jo))["offer_response"] == "accepted"
        assert asyncio.run(ap.state(jo))["offer_response"] == "accepted"
        with pytest.raises(HTTPException, match="already responded"):
            asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="decline"), jo))

    def test_confirming_the_place_is_what_lets_them_in(self, monkeypatch):
        fake_db, _ = self._setup(monkeypatch, status=ap.S_ACCEPTED)
        assert fake_db.collections["users"]["u1"]["membership"] == mb.M_PUBLIC      # accepted, not yet in
        asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="accept"), User(id="u1", username="jo")))
        assert fake_db.collections["users"]["u1"]["membership"] == mb.M_QUANT_BOOTCAMP

    def test_declining_leaves_their_membership_as_it_was(self, monkeypatch):
        fake_db, _ = self._setup(monkeypatch, status=ap.S_ACCEPTED)
        asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="decline"), User(id="u1", username="jo")))
        assert fake_db.collections[ap.COLLECTION]["u1"]["offer_response"]["response"] == "declined"
        assert fake_db.collections["users"]["u1"]["membership"] == mb.M_PUBLIC

    def test_an_analyst_offer_works_the_same_way(self, monkeypatch):
        fake_db, _ = self._setup(monkeypatch, programme=mb.M_QUANT_ANALYST, status=ap.S_ACCEPTED)
        asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="accept"), User(id="u1", username="jo")))
        assert fake_db.collections["users"]["u1"]["membership"] == mb.M_QUANT_ANALYST

    def test_an_open_offer_must_be_answered_before_applying_again(self, monkeypatch):
        self._setup(monkeypatch, status=ap.S_ACCEPTED)
        jo = User(id="u1", username="jo")
        assert asyncio.run(ap.state(jo))["can_apply_again"] is False
        with pytest.raises(HTTPException, match="offer waiting"):
            asyncio.run(ap.start_application(ap.StartApplication(
                programme=mb.M_QUANT_ANALYST, oxford_email="jo@merton.ox.ac.uk", confirms_one_track=True,
                confirms_oxford_student=True), jo))

    def test_the_analyst_note_carries_the_confirm_button(self, monkeypatch):
        self._setup(monkeypatch, programme=mb.M_QUANT_ANALYST)
        captured, capture = self._accept()
        monkeypatch.setattr(ap.mailer, "send_email", capture)
        asyncio.run(ap.decide("u1", ap.Decision(decision="accept"), User(id="r1", username="priya")))
        assert captured[0]["cta_label"] == "Confirm your place" and "/auth/email-link?t=" in captured[0]["cta_url"]

    def test_no_offer_to_respond_to_before_acceptance(self, monkeypatch):
        self._setup(monkeypatch, status=ap.S_SHORTLISTED)
        with pytest.raises(HTTPException):
            asyncio.run(ap.respond_to_offer(ap.OfferResponse(response="accept"), User(id="u1", username="jo")))

    def test_the_review_page_shows_the_reply(self, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        base = {"status": ap.S_ACCEPTED, "programme": mb.M_QUANT_BOOTCAMP, "decided_at": now}
        html = TestScoringView()._render(monkeypatch, {
            "a": {"user_id": "a", "username": "a", **base, "offer_response": {"response": "accepted", "at": now}},
            "b": {"user_id": "b", "username": "b", **base, "offer_response": {"response": "declined", "at": now}},
            "c": {"user_id": "c", "username": "c", **base}})
        assert "offer accepted" in html and "offer declined" in html and "awaiting reply" in html


class TestMoveToAnalyst:
    def _setup(self, monkeypatch, status=ap.S_SUBMITTED, programme=mb.M_QUANT_BOOTCAMP, membership=None):
        users = {"u1": {"membership": membership}} if membership else {}
        fake_db, sent, _ = _flow_db(monkeypatch, users=users, applications={"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "email": "jo@example.com",
            "oxford_email": "jo@merton.ox.ac.uk", "programme": programme, "status": status}})
        return fake_db, sent

    def test_a_bootcamp_application_moves_to_analyst_and_is_told(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch, status=ap.S_SHORTLISTED)
        assert asyncio.run(ap.move_to_analyst("u1", User(id="r1", username="priya"))) == \
            {"ok": True, "programme": mb.M_QUANT_ANALYST}
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["programme"] == mb.M_QUANT_ANALYST and stored["status"] == ap.S_SHORTLISTED
        assert stored["moved_to_analyst"]["by"] == "priya"
        assert sent[0]["subject"] == "Alpha Fund: your application has moved to Quant Analyst"
        assert "a better fit for your experience" in sent[0]["body_html"]
        assert "still shortlisted for interview" in sent[0]["body_html"]

    @pytest.mark.parametrize("status, programme", [
        (ap.S_CV, mb.M_QUANT_BOOTCAMP), (ap.S_ACCEPTED, mb.M_QUANT_BOOTCAMP), (ap.S_SUBMITTED, mb.M_QUANT_ANALYST)])
    def test_only_undecided_bootcamp_applications(self, monkeypatch, status, programme):
        _, sent = self._setup(monkeypatch, status=status, programme=programme)
        with pytest.raises(HTTPException):
            asyncio.run(ap.move_to_analyst("u1", User(id="r1", username="priya")))
        assert sent == []

    def test_the_card_offers_it_and_records_it(self, monkeypatch):
        html = TestScoringView()._render(monkeypatch, {"u1": {
            "user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_BOOTCAMP}})
        assert "Move to Quant Analyst" in html and 'data-endpoint="move-to-analyst"' in html
        html = TestScoringView()._render(monkeypatch, {"u1": {
            "user_id": "u1", "username": "jo", "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_ANALYST,
            "moved_to_analyst": {"from": mb.M_QUANT_BOOTCAMP, "to": mb.M_QUANT_ANALYST, "by": "priya",
                                 "at": dt.datetime(2026, 10, 10, 12, 0, tzinfo=dt.timezone.utc)}}})
        assert "moved from Quant Bootcamp" in html and "Moved from Quant Bootcamp to Quant Analyst." in html


class TestRequestMoreAvailability:
    def _setup(self, monkeypatch, **extra):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "email": "jo@example.com",
            "oxford_email": "jo@merton.ox.ac.uk", "programme": mb.M_QUANT_BOOTCAMP, "status": ap.S_SHORTLISTED,
            **extra}})
        return fake_db, sent

    def _ask(self, note=None):
        return asyncio.run(ap.request_more_availability("u1", ap.AvailabilityRequest(note=note),
                                                        User(id="r1", username="priya")))

    def test_it_emails_them_and_records_who_asked(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch, availability=["2026-10-12T10:00"])
        self._ask("Any weekday evening works for us")
        assert sent[0]["to"] == "jo@merton.ox.ac.uk, jo@example.com"
        assert sent[0]["subject"] == "Alpha Fund: could you add more interview availability?"
        assert "having trouble finding a time" in sent[0]["body_html"]
        assert "Any weekday evening works for us" in sent[0]["body_html"]
        req = fake_db.collections[ap.COLLECTION]["u1"]["availability_requests"]
        assert len(req) == 1 and req[0]["by"] == "priya"

    def test_someone_with_no_availability_is_asked_for_it(self, monkeypatch):
        _, sent = self._setup(monkeypatch)
        self._ask()
        assert "haven't received your availability" in sent[0]["body_html"]

    def test_a_booked_candidate_is_asked_for_a_new_time_and_their_grid_reopens(self, monkeypatch):
        """The no-show case: the booking stays, but they can change their availability."""
        when = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)
        fake_db, sent = self._setup(monkeypatch, availability=["2026-10-12T10:00"],
                                    interview={"status": ap.INTERVIEW_CONFIRMED, "when": when, "interviewer_id": "qa1"})
        jo = User(id="u1", username="jo")
        assert asyncio.run(ap.state(jo))["availability_locked"] is True
        with pytest.raises(HTTPException, match="already scheduled"):
            asyncio.run(ap.submit_availability(ap.AvailabilitySubmit(slots=[]), jo))

        assert self._ask("Sorry we missed you this morning")["reopened"] is True
        assert "find a new time for your <strong>Quant Bootcamp</strong> interview" in sent[0]["body_html"]
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["availability_reopened"] is True and stored["interview"]["status"] == ap.INTERVIEW_CONFIRMED
        assert asyncio.run(ap.state(jo))["availability_locked"] is False
        assert ap._availability_locked(stored) is False

    def test_booking_a_new_time_locks_it_again(self, monkeypatch):
        application = {"interview": {"status": ap.INTERVIEW_CONFIRMED}, "availability_reopened": True}
        assert ap._availability_locked(application) is False
        application.pop("availability_reopened")      # what schedule_interview does on booking
        assert ap._availability_locked(application) is True

    def test_the_card_offers_a_new_availability_request_for_a_booked_candidate(self, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        html = TestScoringView()._render(monkeypatch, {"u1": {
            "user_id": "u1", "username": "jo", "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_BOOTCAMP,
            "shortlisted_at": now, "interview": {"status": ap.INTERVIEW_CONFIRMED, "when": now,
                                                 "interviewer_id": "admin1", "interviewer_name": "root"}}})
        assert "Request new availability" in html and 'data-booked="1"' in html

    def test_only_for_shortlisted_candidates(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch)
        fake_db.collections[ap.COLLECTION]["u1"]["status"] = ap.S_SUBMITTED
        with pytest.raises(HTTPException):
            self._ask()
        assert sent == []

    def test_the_card_shows_the_request_and_whether_they_updated(self, monkeypatch):
        asked = dt.datetime(2026, 10, 10, 9, 0, tzinfo=dt.timezone.utc)
        base = {"username": "jo", "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_BOOTCAMP,
                "shortlisted_at": asked, "availability_requests": [{"by": "priya", "at": asked, "note": ""}]}
        html = TestScoringView()._render(monkeypatch, {
            "a": {"user_id": "a", **base},
            "b": {"user_id": "b", **base, "availability": ["2026-10-12T10:00"],
                  "availability_updated_at": asked + dt.timedelta(hours=2)}})
        assert "Request more availability" in html
        assert "Asked by priya on 10 Oct, 09:00" in html
        assert "not updated yet" in html and "they've updated it since" in html


class TestInterviewedWaitlist:
    def _setup(self, monkeypatch, status=ap.S_SHORTLISTED):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "email": "jo@example.com",
            "programme": mb.M_QUANT_BOOTCAMP, "status": status}})
        return fake_db, sent

    def _mark(self, on=True):
        return asyncio.run(ap.mark_waitlist("u1", ap.WaitlistMark(on=on), User(id="r1", username="priya")))

    def test_marking_and_unmarking_records_who_and_emails_nobody(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch)
        assert self._mark()["waitlisted"] is True
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["waitlist"]["by"] == "priya" and stored["status"] == ap.S_SHORTLISTED
        self._mark(on=False)
        assert fake_db.collections[ap.COLLECTION]["u1"]["waitlist"] is None
        assert sent == []

    @pytest.mark.parametrize("status", [ap.S_SUBMITTED, ap.S_ACCEPTED, ap.S_REJECTED])
    def test_only_for_shortlisted_candidates(self, monkeypatch, status):
        self._setup(monkeypatch, status=status)
        with pytest.raises(HTTPException):
            self._mark()

    def test_the_orange_marker_shows_on_the_summary_and_card(self, monkeypatch):
        now = dt.datetime(2026, 10, 13, 18, 0, tzinfo=dt.timezone.utc)
        html = TestScoringView()._render(monkeypatch, {
            "w": {"user_id": "w", "username": "w", "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_BOOTCAMP,
                  "shortlisted_at": now, "waitlist": {"by": "priya", "at": now}},
            "n": {"user_id": "n", "username": "n", "status": ap.S_SHORTLISTED, "programme": mb.M_QUANT_BOOTCAMP,
                  "shortlisted_at": now}})
        assert html.count('class="apa-tag is-orange">interviewed + waitlist') == 1          # summary row
        assert html.count('class="apa-tag is-orange" title="Waitlisted by priya">') == 1    # card
        assert "Remove from waitlist" in html and "Interviewed + waitlist</button>" in html
        assert "Waitlisted by priya, 13 Oct 18:00" in html

    def test_the_marker_goes_once_they_are_decided(self, monkeypatch):
        now = dt.datetime(2026, 10, 13, 18, 0, tzinfo=dt.timezone.utc)
        html = TestScoringView()._render(monkeypatch, {"a": {
            "user_id": "a", "username": "a", "status": ap.S_ACCEPTED, "programme": mb.M_QUANT_BOOTCAMP,
            "decided_at": now, "waitlist": {"by": "priya", "at": now}}})
        assert 'class="apa-tag is-orange"' not in html and "Remove from waitlist" not in html


class TestRejectLater:
    def _setup(self, monkeypatch, status=ap.S_SUBMITTED, **extra):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": {
            "user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "email": "jo@example.com",
            "programme": mb.M_QUANT_BOOTCAMP, "status": status, **extra}})
        return fake_db, sent

    def _mark(self, on=True):
        return asyncio.run(ap.mark_reject_later("u1", ap.WaitlistMark(on=on), User(id="r1", username="priya")))

    @pytest.mark.parametrize("status", [ap.S_SUBMITTED, ap.S_SHORTLISTED])
    def test_a_reminder_only_nothing_is_rejected_or_sent(self, monkeypatch, status):
        fake_db, sent = self._setup(monkeypatch, status=status)
        assert self._mark()["reject_later"] is True
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["reject_later"]["by"] == "priya" and stored["status"] == status
        assert sent == []
        self._mark(on=False)
        assert fake_db.collections[ap.COLLECTION]["u1"]["reject_later"] is None

    @pytest.mark.parametrize("status", [ap.S_CV, ap.S_ACCEPTED, ap.S_REJECTED])
    def test_only_for_undecided_applications(self, monkeypatch, status):
        self._setup(monkeypatch, status=status)
        with pytest.raises(HTTPException):
            self._mark()

    def test_it_and_the_waitlist_replace_each_other(self, monkeypatch):
        now = dt.datetime.now(dt.timezone.utc)
        fake_db, _ = self._setup(monkeypatch, status=ap.S_SHORTLISTED, waitlist={"by": "al", "at": now})
        self._mark()
        assert fake_db.collections[ap.COLLECTION]["u1"]["waitlist"] is None
        asyncio.run(ap.mark_waitlist("u1", ap.WaitlistMark(on=True), User(id="r1", username="priya")))
        assert fake_db.collections[ap.COLLECTION]["u1"]["reject_later"] is None

    def test_the_marker_shows_on_the_summary_and_card_until_decided(self, monkeypatch):
        now = dt.datetime(2026, 10, 14, 10, 0, tzinfo=dt.timezone.utc)
        mark = {"by": "priya", "at": now}
        html = TestScoringView()._render(monkeypatch, {
            "s": {"user_id": "s", "username": "s", "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_BOOTCAMP, "reject_later": mark},
            "r": {"user_id": "r", "username": "r", "status": ap.S_REJECTED, "programme": mb.M_QUANT_BOOTCAMP,
                  "decided_at": now, "reject_later": mark}})
        assert html.count('class="apa-tag is-reject-later">reject later') == 1            # summary row, "s" only
        assert html.count('class="apa-tag is-reject-later" title="Marked by priya">') == 1
        assert "Remove reject later" in html and "Marked by priya, 14 Oct 10:00" in html



class TestClosingDates:
    """New applications close at midnight on 14 Oct (UK); applications already
    started can be finished until midnight on 15 Oct."""

    NEW = dt.datetime(2026, 10, 14, 23, 0, tzinfo=dt.timezone.utc)       # = 00:00 BST on the 15th
    STARTED = dt.datetime(2026, 10, 15, 23, 0, tzinfo=dt.timezone.utc)

    def _at(self, monkeypatch, when):
        monkeypatch.setattr(ap, "NEW_APPLICATIONS_CLOSE", self.NEW)
        monkeypatch.setattr(ap, "STARTED_APPLICATIONS_CLOSE", self.STARTED)
        monkeypatch.setattr(ap, "_now", lambda: when)

    def _db(self, monkeypatch, application=None):
        fake_db, sent, _ = _flow_db(monkeypatch, applications={"u1": application} if application else {},
                                    users={"u1": {"username": "jo", "email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER}})
        return fake_db

    def _start(self):
        return asyncio.run(ap.start_application(ap.StartApplication(
            programme=mb.M_QUANT_BOOTCAMP, confirms_one_track=True), User(id="u1", username="jo")))

    def test_the_real_dates_are_midnight_uk_time(self):
        # The constants are patched in every test, so check the values as written.
        src = open(ap.__file__).read()
        assert 'NEW_APPLICATIONS_CLOSE = dt.datetime(2026, 10, 15, 0, 0, tzinfo=ZoneInfo("Europe/London"))' in src
        assert 'STARTED_APPLICATIONS_CLOSE = dt.datetime(2026, 10, 16, 0, 0, tzinfo=ZoneInfo("Europe/London"))' in src
        london = ap.LONDON_TZ
        assert dt.datetime(2026, 10, 15, 0, 0, tzinfo=london).astimezone(dt.timezone.utc) == self.NEW
        assert dt.datetime(2026, 10, 16, 0, 0, tzinfo=london).astimezone(dt.timezone.utc) == self.STARTED

    def test_a_new_application_can_start_until_midnight_tonight(self, monkeypatch):
        self._at(monkeypatch, self.NEW - dt.timedelta(minutes=1))
        fake_db = self._db(monkeypatch)
        assert self._start()["ok"] is True

    def test_no_new_application_after_midnight_tonight(self, monkeypatch):
        self._at(monkeypatch, self.NEW + dt.timedelta(minutes=1))
        fake_db = self._db(monkeypatch)
        with pytest.raises(HTTPException, match="Applications are now closed"):
            self._start()
        assert "u1" not in fake_db.collections[ap.COLLECTION]

    def test_a_started_application_can_go_on_until_midnight_tomorrow(self, monkeypatch):
        self._at(monkeypatch, self.STARTED - dt.timedelta(minutes=5))
        self._db(monkeypatch, {"user_id": "u1", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
                               "oxford_email": "jo@merton.ox.ac.uk", "oxford_email_verified": True})
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), User(id="u1", username="jo")))

    @pytest.mark.parametrize("step", ["ticket", "oa"])
    def test_nothing_moves_forward_after_midnight_tomorrow(self, monkeypatch, step):
        self._at(monkeypatch, self.STARTED + dt.timedelta(minutes=1))
        status = ap.S_CV if step == "ticket" else ap.S_OA_READY
        self._db(monkeypatch, {"user_id": "u1", "status": status, "programme": mb.M_QUANT_BOOTCAMP,
                               "oxford_email": "jo@merton.ox.ac.uk", "oxford_email_verified": True,
                               "cv_blob_path": "cvs/jo.pdf"})
        jo = User(id="u1", username="jo")
        with pytest.raises(HTTPException, match="closed at midnight on Thursday 15 October"):
            if step == "ticket":
                asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), jo))
            else:
                asyncio.run(ap.start_oa(jo))

    def test_the_state_tells_the_page_which_deadline_applies(self, monkeypatch):
        self._at(monkeypatch, self.NEW + dt.timedelta(hours=1))
        self._db(monkeypatch, {"user_id": "u1", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
                               "oxford_email": "jo@merton.ox.ac.uk", "oxford_email_verified": True})
        st = asyncio.run(ap.state(User(id="u1", username="jo")))
        assert st["new_applications_open"] is False and st["started_applications_open"] is True
        assert st["started_close_label"] == "midnight on Thursday 15 October"


class TestCloseUnfinished:
    CLOSE = dt.datetime(2026, 10, 15, 23, 0, tzinfo=dt.timezone.utc)

    def _setup(self, monkeypatch, when):
        monkeypatch.setattr(ap, "STARTED_APPLICATIONS_CLOSE", self.CLOSE)
        monkeypatch.setattr(ap, "CLOSE_JOB_TOKEN", "s3cret")
        monkeypatch.setattr(ap, "_now", lambda: when)
        base = {"programme": mb.M_QUANT_BOOTCAMP, "email": "x@gmail.com"}
        fake_db, sent, _ = _flow_db(monkeypatch, applications={
            "cv": {"user_id": "cv", "full_name": "Cee Vee", "status": ap.S_CV, "oxford_email": "cv@ox.ac.uk",
                   "oxford_email_verified": True, **base},
            "ready": {"user_id": "ready", "full_name": "Red Dee", "status": ap.S_OA_READY, "oxford_email": "rd@ox.ac.uk", **base},
            "unconf": {"user_id": "unconf", "full_name": "Un Conf", "status": ap.S_CV, "oxford_email": "uc@ox.ac.uk",
                       "oxford_email_verified": False, **base},
            "done": {"user_id": "done", "full_name": "Sub Mitted", "status": ap.S_SUBMITTED, **base},
            "short": {"user_id": "short", "full_name": "Short Listed", "status": ap.S_SHORTLISTED, **base},
            "expired": {"user_id": "expired", "full_name": "Ex Pired", "status": ap.S_OA_ACTIVE, **base,
                        "oa": {"started_at": self.CLOSE - dt.timedelta(minutes=30), "section": "estimation",
                               "estimation_started_at": self.CLOSE - dt.timedelta(minutes=25),
                               "motivation": {"text": "m"}, "estimation": {"text": "e"}}},
        })
        return fake_db, sent

    def _req(self, token="s3cret"):
        from starlette.requests import Request
        return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "root_path": "",
                        "server": ("t", 443), "scheme": "https", "headers": [(b"x-job-token", token.encode())]})

    def test_it_needs_the_job_token(self, monkeypatch):
        self._setup(monkeypatch, self.CLOSE + dt.timedelta(minutes=5))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.close_unfinished(self._req("wrong")))
        assert exc.value.status_code == 403

    def test_it_wont_run_before_the_deadline_but_a_dry_run_can(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch, self.CLOSE - dt.timedelta(hours=1))
        with pytest.raises(HTTPException, match="haven't closed"):
            asyncio.run(ap.close_unfinished(self._req()))
        out = asyncio.run(ap.close_unfinished(self._req(), dry_run=True))
        assert sorted(out["names"]) == ["Cee Vee", "Red Dee", "Un Conf"]
        assert fake_db.collections[ap.COLLECTION]["cv"]["status"] == ap.S_CV and sent == []

    def test_after_the_deadline_unfinished_are_rejected_and_told_finished_are_kept(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch, self.CLOSE + dt.timedelta(minutes=5))
        out = asyncio.run(ap.close_unfinished(self._req()))
        apps = fake_db.collections[ap.COLLECTION]
        assert out["rejected"] == 3
        for uid in ("cv", "ready", "unconf"):
            assert apps[uid]["status"] == ap.S_REJECTED and apps[uid]["closed_unsubmitted"] is True
        assert apps["done"]["status"] == ap.S_SUBMITTED and apps["short"]["status"] == ap.S_SHORTLISTED
        assert apps["expired"]["status"] == ap.S_SUBMITTED          # their sitting ran out: it counts as submitted
        closing = [m for m in sent if m["subject"] == "Alpha Fund: your application"]
        assert len(closing) == 3
        assert next(m for m in closing if "Un Conf" in m["body_html"])["to"] == "x@gmail.com"   # sign-in only
        assert "wasn't submitted by then" in closing[0]["body_html"]

    def test_running_it_again_changes_nothing(self, monkeypatch):
        fake_db, sent = self._setup(monkeypatch, self.CLOSE + dt.timedelta(minutes=5))
        asyncio.run(ap.close_unfinished(self._req()))
        before = len(sent)
        assert asyncio.run(ap.close_unfinished(self._req()))["rejected"] == 0
        assert len(sent) == before


class TestMailDomainCheck:
    """A typed Oxford address at a domain that can't take mail (a typo'd
    college) is refused at once, instead of sending a code that bounces."""

    def _start(self, monkeypatch, oxford, takes_mail):
        fake_db, sent, _ = _flow_db(monkeypatch, users={"u1": {
            "username": "jo", "email": "someone@gmail.com", "membership": mb.M_PUBLIC}})
        monkeypatch.setattr(ap, "_domain_takes_mail", takes_mail)
        user = User(id="u1", username="jo")
        return fake_db, sent, asyncio.run(ap.start_application(ap.StartApplication(
            confirms_one_track=True, programme=mb.M_QUANT_BOOTCAMP, oxford_email=oxford,
            confirms_oxford_student=True), user))

    def test_a_typo_college_is_refused_with_the_right_one(self, monkeypatch):
        looked_up = []
        async def takes_mail(domain):
            looked_up.append(domain)
            return domain != "pemb.ox.ac.uk"
        with pytest.raises(HTTPException) as exc:
            self._start(monkeypatch, "felix@pemb.ox.ac.uk", takes_mail)
        assert exc.value.status_code == 400
        assert "no such domain as pemb.ox.ac.uk" in exc.value.detail
        assert "Did you mean felix@pmb.ox.ac.uk?" in exc.value.detail
        assert looked_up == ["pemb.ox.ac.uk"]

    def test_an_unknown_typo_is_refused_with_a_hint(self, monkeypatch):
        async def takes_mail(domain):
            return False
        with pytest.raises(HTTPException) as exc:
            self._start(monkeypatch, "jo@kebel.ox.ac.uk", takes_mail)
        assert "Check it for typos" in exc.value.detail

    def test_a_real_domain_gets_its_code(self, monkeypatch):
        async def takes_mail(domain):
            return domain == "merton.ox.ac.uk"
        fake_db, sent, result = self._start(monkeypatch, "jo@merton.ox.ac.uk", takes_mail)
        assert result["needs_email_code"] is True and sent[-1]["to"] == "jo@merton.ox.ac.uk"

    def test_the_accounts_own_address_is_not_looked_up(self, monkeypatch):
        async def takes_mail(domain):
            raise AssertionError("looked up " + domain)
        fake_db, sent, _ = _flow_db(monkeypatch, users={"u1": {
            "username": "jo", "email": "jo@merton.ox.ac.uk", "membership": mb.M_MEMBER}})
        monkeypatch.setattr(ap, "_domain_takes_mail", takes_mail)
        result = asyncio.run(ap.start_application(ap.StartApplication(
            confirms_one_track=True, programme=mb.M_QUANT_BOOTCAMP), User(id="u1", username="jo")))
        assert result["needs_email_code"] is False

    def test_the_lookup_itself(self, monkeypatch):
        import dns.resolver

        class Resolver:
            lifetime = None
            async def resolve(self, domain, kind):
                if domain == "pemb.ox.ac.uk":
                    raise dns.resolver.NXDOMAIN()
                if domain == "a-only.ox.ac.uk" and kind == "MX":
                    raise dns.resolver.NoAnswer()
                if domain == "down.ox.ac.uk":
                    raise dns.resolver.LifetimeTimeout()
                return ["ok"]
        import dns.asyncresolver
        monkeypatch.setattr(dns.asyncresolver, "Resolver", Resolver)
        monkeypatch.setattr(ap, "_mail_domain_cache", {})
        lookup = _REAL_DOMAIN_LOOKUP
        assert asyncio.run(lookup("pmb.ox.ac.uk")) is True
        assert asyncio.run(lookup("pemb.ox.ac.uk")) is False
        assert asyncio.run(lookup("a-only.ox.ac.uk")) is True
        assert asyncio.run(lookup("down.ox.ac.uk")) is True     # our problem, not theirs
        assert ap._mail_domain_cache == {"pmb.ox.ac.uk": True, "pemb.ox.ac.uk": False, "a-only.ox.ac.uk": True}


class TestConfirmEmailByHand:
    """When the codes never arrive, an admin confirms the address from the
    review page and the applicant is told at both addresses."""

    def _db(self, monkeypatch):
        return _flow_db(monkeypatch,
                        applications={"u1": {"user_id": "u1", "username": "jo", "full_name": "Jo Bloggs",
                                             "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
                                             "email": "jo@gmail.com", "oxford_email": "jo@keble.ox.ac.uk",
                                             "oxford_email_verified": False,
                                             "oxford_email_check": {"to": "jo@keble.ox.ac.uk", "sends": 4, "codes": [],
                                                                    "sent_at": dt.datetime(2026, 10, 14, 21, 40, tzinfo=dt.timezone.utc)}}},
                        users={"u1": {"username": "jo", "email": "jo@gmail.com", "membership": mb.M_PUBLIC}})

    def _page(self, is_admin=True):
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        return asyncio.run(ap.admin_applications(request, User(id="r1", username="al", is_admin=is_admin))).body.decode()

    def test_the_card_shows_they_are_stuck_and_offers_the_button(self, monkeypatch):
        self._db(monkeypatch)
        html = self._page()
        assert "waiting for email code (4 sent)" in html
        assert "last 14 Oct, 21:40" in html
        assert "confirmEmail(&#34;u1&#34;, &#34;jo@keble.ox.ac.uk&#34;, this)" in html
        assert "Confirm Oxford email" in html

    def test_confirming_unblocks_them_and_tells_them(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        out = asyncio.run(ap.confirm_oxford_email("u1", User(id="a1", username="snow", is_admin=True)))
        stored = fake_db.collections[ap.COLLECTION]["u1"]
        assert stored["oxford_email_verified"] is True and stored["oxford_email_verified_by"] == "snow"
        assert "oxford_email_check" not in stored
        assert sent[-1]["subject"] == "Alpha Fund: your Oxford email is confirmed"
        assert "jo@keble.ox.ac.uk" in sent[-1]["to"] and "jo@gmail.com" in sent[-1]["to"]
        assert out["sent_to"] == sent[-1]["to"]
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), User(id="u1", username="jo")))
        html = self._page()
        assert "email confirmed by snow" in html and "Confirm Oxford email" not in html

    def test_confirming_twice_or_a_missing_application_is_refused(self, monkeypatch):
        self._db(monkeypatch)
        admin = User(id="a1", username="snow", is_admin=True)
        asyncio.run(ap.confirm_oxford_email("u1", admin))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.confirm_oxford_email("u1", admin))
        assert exc.value.status_code == 409
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.confirm_oxford_email("nobody", admin))
        assert exc.value.status_code == 404

    def test_the_review_page_wires_the_button_to_the_endpoint(self):
        src = Path(ap.__file__).parent.joinpath("templates", "applications_admin.html").read_text()
        assert "/confirm-email`" in src and "async function confirmEmail(" in src
        assert "Mark ${email} as confirmed without a code" in src
        js = Path(ap.__file__).parent.joinpath("static", "apply.js").read_text()
        assert "Any code we've sent you in the last 30 minutes works" in js
        assert "/Wait (\\d+)s/" in js
        assert 'apply.js?v=19' in Path(ap.__file__).parent.joinpath("templates", "apply.html").read_text()


class TestReopenForOnePerson:
    """After the close, an admin can let one person (by email) sign up or
    finish until the end of a given day, without moving the deadline."""

    NEW = dt.datetime(2026, 10, 14, 23, 0, tzinfo=dt.timezone.utc)
    STARTED = dt.datetime(2026, 10, 15, 23, 0, tzinfo=dt.timezone.utc)
    NOW = dt.datetime(2026, 10, 16, 10, 0, tzinfo=dt.timezone.utc)      # the morning after the close
    ADMIN = User(id="a1", username="snow", is_admin=True)

    def _db(self, monkeypatch, application=None, account_email="anqi@gmail.com"):
        monkeypatch.setattr(ap, "NEW_APPLICATIONS_CLOSE", self.NEW)
        monkeypatch.setattr(ap, "STARTED_APPLICATIONS_CLOSE", self.STARTED)
        monkeypatch.setattr(ap, "_now", lambda: self.NOW)
        return _flow_db(monkeypatch, applications={"u1": application} if application else {},
                        users={"u1": {"username": "anqi", "email": account_email, "membership": mb.M_PUBLIC}})

    def _reopen(self, email="anqi.zu@stcatz.ox.ac.uk", until="2026-10-18"):
        return asyncio.run(ap.reopen_for(ap.ReopenRequest(email=email, until=until), self.ADMIN))

    def _start(self):
        return asyncio.run(ap.start_application(ap.StartApplication(
            programme=mb.M_QUANT_BOOTCAMP, oxford_email="anqi.zu@stcatz.ox.ac.uk", confirms_oxford_student=True,
            confirms_one_track=True), User(id="u1", username="anqi")))

    def test_the_reopening_is_stored_until_the_end_of_that_uk_day(self, monkeypatch):
        fake_db, _, _ = self._db(monkeypatch)
        out = self._reopen(email=" Anqi.Zu@stcatz.ox.ac.uk ")
        stored = fake_db.collections[ap.EXTENSIONS]["anqi.zu@stcatz.ox.ac.uk"]
        assert stored["until"] == dt.datetime(2026, 10, 19, 0, 0, tzinfo=ap.LONDON_TZ) and stored["by"] == "snow"
        assert out == {"ok": True, "email": "anqi.zu@stcatz.ox.ac.uk", "until_label": "midnight on Sunday 18 October"}

    @pytest.mark.parametrize("email,until,words", [
        ("not-an-email", "2026-10-18", "email"), ("a@b.co", "18/10/2026", "YYYY-MM-DD"), ("a@b.co", "2026-10-15", "already ended")])
    def test_bad_requests_are_refused(self, monkeypatch, email, until, words):
        self._db(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            self._reopen(email=email, until=until)
        assert exc.value.status_code == 400 and words in exc.value.detail

    def test_without_it_a_new_application_is_closed(self, monkeypatch):
        self._db(monkeypatch)
        with pytest.raises(HTTPException, match="Applications are now closed"):
            self._start()

    def test_reopened_by_the_oxford_email_they_type_they_can_start(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        self._reopen()
        assert self._start()["ok"] is True
        st = asyncio.run(ap.state(User(id="u1", username="anqi")))
        assert st["new_applications_open"] is True and st["started_applications_open"] is True
        assert st["reopened_until_label"] == "midnight on Sunday 18 October"

    def test_reopened_by_the_account_email_works_before_they_type_anything(self, monkeypatch):
        self._db(monkeypatch)
        self._reopen(email="anqi@gmail.com")
        st = asyncio.run(ap.state(User(id="u1", username="anqi")))
        assert st["new_applications_open"] is True and st["reopened_until_label"] == "midnight on Sunday 18 October"
        assert self._start()["ok"] is True

    def test_a_started_application_can_go_on_and_the_close_out_leaves_it(self, monkeypatch):
        app = {"user_id": "u1", "username": "anqi", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
               "email": "anqi@gmail.com", "oxford_email": "anqi.zu@stcatz.ox.ac.uk", "oxford_email_verified": True}
        fake_db, sent, _ = self._db(monkeypatch, application=app)
        jo = User(id="u1", username="anqi")
        with pytest.raises(HTTPException, match="closed at midnight"):
            asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), jo))
        self._reopen()
        asyncio.run(ap.choose_event_ticket(ap.EventTicketChoice(ticket="none"), jo))
        monkeypatch.setattr(ap, "CLOSE_JOB_TOKEN", "t")
        from starlette.requests import Request
        request = Request({"type": "http", "method": "POST", "path": "/apply/internal/close-unfinished",
                           "headers": [(b"x-job-token", b"t")], "query_string": b"", "server": ("t", 80),
                           "scheme": "http", "root_path": ""})
        out = asyncio.run(ap.close_unfinished(request))
        assert fake_db.collections[ap.COLLECTION]["u1"]["status"] == ap.S_CV and out["rejected"] == 0

    def test_it_runs_out(self, monkeypatch):
        self._db(monkeypatch)
        self._reopen(until="2026-10-18")
        monkeypatch.setattr(ap, "_now", lambda: dt.datetime(2026, 10, 19, 0, 1, tzinfo=ap.LONDON_TZ))
        with pytest.raises(HTTPException, match="Applications are now closed"):
            self._start()
        assert asyncio.run(ap.state(User(id="u1", username="anqi")))["reopened_until_label"] == ""

    def test_the_review_page_has_the_form_and_tags_the_card(self, monkeypatch):
        app = {"user_id": "u1", "username": "anqi", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP,
               "email": "anqi@gmail.com", "oxford_email": "anqi.zu@stcatz.ox.ac.uk", "oxford_email_verified": True}
        self._db(monkeypatch, application=app)
        self._reopen()
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, self.ADMIN)).body.decode()
        # An async handler returns a Promise (truthy), so "return reopenFor(this)" would let the
        # native GET submit go ahead as well; the false has to be literal.
        assert 'onsubmit="reopenFor(this); return false;"' in html and "/apply/admin/reopen" in html
        assert "reopened until midnight on Sunday 18 October" in html
        assert "Reopened: anqi.zu@stcatz.ox.ac.uk until midnight on Sunday 18 October" in html
        js = Path(ap.__file__).parent.joinpath("static", "apply.js").read_text()
        assert "Your application has been reopened until" in js



class TestEmailCodeCooldownOnScreen:
    """The "Send a new code" button starts counting down as soon as the code
    screen shows, since a code has only just gone out."""

    def test_the_state_says_how_long_until_a_resend(self, monkeypatch):
        now = dt.datetime(2026, 10, 19, 10, 0, tzinfo=dt.timezone.utc)
        monkeypatch.setattr(ap, "_now", lambda: now)
        app = {"user_id": "u1", "status": ap.S_CV, "programme": mb.M_QUANT_BOOTCAMP, "oxford_email": "jo@keble.ox.ac.uk",
               "oxford_email_verified": False, "oxford_email_check": {"sent_at": now - dt.timedelta(seconds=15)}}
        _flow_db(monkeypatch, applications={"u1": app},
                 users={"u1": {"username": "jo", "email": "jo@gmail.com", "membership": mb.M_PUBLIC}})
        st = asyncio.run(ap.state(User(id="u1", username="jo")))
        assert st["needs_email_code"] is True and st["email_code_resend_in"] == 46
        app["oxford_email_check"]["sent_at"] = now - dt.timedelta(seconds=90)
        assert asyncio.run(ap.state(User(id="u1", username="jo")))["email_code_resend_in"] == 0

    def test_the_page_uses_it(self):
        js = Path(ap.__file__).parent.joinpath("static", "apply.js").read_text()
        assert "if (state.email_code_resend_in > 0) cooldown(state.email_code_resend_in);" in js


class TestAvailabilityReminder:
    """Re-sending the shortlist email, with an apology, to shortlisted
    applicants who haven't given availability."""

    ADMIN = User(id="a1", username="snow", is_admin=True)

    def _db(self, monkeypatch):
        base = {"programme": mb.M_QUANT_BOOTCAMP, "oxford_email_verified": True}
        apps = {
            "due":      {**base, "user_id": "due", "full_name": "Ada Due", "status": ap.S_SHORTLISTED, "oxford_email": "ada@keble.ox.ac.uk"},
            "given":    {**base, "user_id": "given", "full_name": "Gil Given", "status": ap.S_SHORTLISTED,
                         "oxford_email": "gil@keble.ox.ac.uk", "availability": ["2026-10-20T09:00:00+00:00"]},
            "booked":   {**base, "user_id": "booked", "full_name": "Bo Booked", "status": ap.S_SHORTLISTED,
                         "oxford_email": "bo@keble.ox.ac.uk", "interview": {"status": "confirmed", "when": ago(-86400), "interviewer_name": "Snow Yan", "interviewer_id": "a1"}},
            "later":    {**base, "user_id": "later", "full_name": "Lee Later", "status": ap.S_SHORTLISTED,
                         "oxford_email": "lee@keble.ox.ac.uk", "reject_later": {"by": "snow", "at": ago(60)}},
            "waitlist": {**base, "user_id": "waitlist", "full_name": "Wyn Wait", "status": ap.S_SHORTLISTED,
                         "oxford_email": "wyn@keble.ox.ac.uk", "waitlist": {"by": "snow", "at": ago(60)}},
            "submitted": {**base, "user_id": "submitted", "full_name": "Sam Sub", "status": ap.S_SUBMITTED,
                          "oxford_email": "sam@keble.ox.ac.uk"},
            "analyst":  {"programme": mb.M_QUANT_ANALYST, "user_id": "analyst", "full_name": "Ann Analyst",
                         "status": ap.S_SHORTLISTED, "oxford_email": "ann@keble.ox.ac.uk"},
        }
        users = {uid: {"username": uid, "email": f"{uid}@gmail.com"} for uid in apps}
        return _flow_db(monkeypatch, applications=apps, users=users)

    def test_the_dry_run_lists_only_those_still_to_give_availability(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        out = asyncio.run(ap.availability_reminder(dry_run=True, admin=self.ADMIN))
        assert out["count"] == 2 and [p["name"] for p in out["people"]] == ["Ada Due", "Ann Analyst"]
        assert sent == []

    def test_it_sends_the_apology_and_records_it(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        out = asyncio.run(ap.availability_reminder(admin=self.ADMIN))
        assert out == {"ok": True, "sent": ["Ada Due", "Ann Analyst"], "failed": []}
        assert len(sent) == 2
        mail = next(m for m in sent if "ada@keble.ox.ac.uk" in m["to"])
        assert mail["subject"] == "Alpha Fund: you've been shortlisted for interview"
        assert "Hi Ada Due," in mail["body_html"] and "Quant Bootcamp" in mail["body_html"]
        assert "held by university mail filters" in mail["body_html"] and "Apologies" in mail["body_html"]
        assert "up to and including Sunday 25 October" in mail["body_html"]
        stored = fake_db.collections[ap.COLLECTION]["due"]
        assert stored["availability_reminded_by"] == "snow" and stored["availability_reminded_at"]
        assert "availability_reminded_at" not in fake_db.collections[ap.COLLECTION]["given"]

    def test_the_review_page_has_the_button_and_confirms_first(self, monkeypatch):
        self._db(monkeypatch)
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, self.ADMIN)).body.decode()
        assert 'onclick="remindAvailability(this)"' in html
        assert "availability-reminder${dry ? \"?dry_run=true\" : \"\"}" in html
        assert "const preview = await call(true);" in html and "if (!confirm(" in html

    def test_the_window_now_runs_to_sunday_25_october_on_both_sides(self):
        assert ap.AVAILABILITY_WINDOW_END == dt.date(2026, 10, 25)
        js = Path(ap.__file__).parent.joinpath("static", "availability.js").read_text()
        assert "const WINDOW_END = { y: 2026, m: 10, d: 25 };" in js
        for page in ("apply.html", "applications_admin.html"):
            assert "availability.js?v=3" in Path(ap.__file__).parent.joinpath("templates", page).read_text()



class TestReviewPageCost:
    """The review page used to read every user three times, every sign-up and
    every application on each load, and reload all of it (3.5 MB) after
    every action. Users and sign-ups are cached for a minute, and an action
    re-fetches only its own card."""

    def _db(self, monkeypatch):
        apps = {f"u{i}": {"user_id": f"u{i}", "username": f"cand{i}", "full_name": f"Cand {i}",
                          "status": ap.S_SUBMITTED, "programme": mb.M_QUANT_BOOTCAMP,
                          "oxford_email": f"c{i}@ox.ac.uk", "submitted_at": ago(3600 * i)} for i in range(1, 6)}
        users = {f"u{i}": {"username": f"cand{i}"} for i in range(1, 6)}
        users["r1"] = {"username": "snow", "full_name": "Snow Yan", "is_admin": True, "email": "s@x.com"}
        fake_db, _, _ = _flow_db(monkeypatch, applications=apps, users=users)
        reads = {"users": 0, "event_signups": 0, ap.COLLECTION: 0}
        real = fake_db.collection

        def counting(name):
            # Every read of these goes through collection(name).get(), and the
            # single-document ones (.document(id).get()) aren't scans; count
            # the whole-collection reads only.
            coll = real(name)
            if name in reads:
                orig_get = coll.get
                state = {"done": False}

                async def get(*a, **k):
                    if not state["done"]:
                        state["done"] = True
                        reads[name] += 1
                    return await orig_get(*a, **k)
                coll.get = get
            return coll
        monkeypatch.setattr(fake_db, "collection", counting)
        return fake_db, reads

    def _page(self, only=None):
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        return asyncio.run(ap.admin_applications(request, User(id="r1", username="snow", is_admin=True), only=only)).body.decode()

    def test_users_and_signups_are_read_once_a_minute_not_three_times_a_load(self, monkeypatch):
        fake_db, reads = self._db(monkeypatch)
        self._page()
        assert reads["users"] == 1 and reads["event_signups"] == 1
        self._page()
        assert reads["users"] == 1 and reads["event_signups"] == 1      # cached
        assert reads[ap.COLLECTION] == 2                                 # applications always fresh
        # A minute later: read once more for that load, then cached again.
        for key, (at, docs) in list(ap._collection_cache.items()):
            ap._collection_cache[key] = (at - ap._CACHE_SECONDS - 1, docs)
        self._page()
        assert reads["users"] == 2 and reads["event_signups"] == 2

    def test_only_renders_just_those_cards_from_just_those_applications(self, monkeypatch):
        fake_db, reads = self._db(monkeypatch)
        html = self._page(only="u2,u4")
        assert 'id="a-u2"' in html and 'id="a-u4"' in html
        assert 'id="a-u1"' not in html and 'id="a-u3"' not in html
        assert reads[ap.COLLECTION] == 0                                 # loaded one by one, not the collection

    def test_a_card_has_the_same_fingerprint_alone_or_with_everyone(self, monkeypatch):
        self._db(monkeypatch)
        full = re.search(r'id="a-u3"[^>]*', self._page()).group(0)
        alone = re.search(r'id="a-u3"[^>]*', self._page(only="u3")).group(0)
        ver = lambda tag: re.search(r'data-ver="([0-9a-f]+)"', tag).group(1)
        assert ver(full) == ver(alone)
        out = asyncio.run(ap.admin_card_versions(User(id="r1", username="snow", is_admin=True)))
        assert out["versions"]["u3"] == ver(full) and set(out["versions"]) == {f"u{i}" for i in range(1, 6)}

    def test_the_page_fetches_only_the_cards_it_needs(self):
        html = Path(ap.__file__).parent.joinpath("templates", "applications_admin.html").read_text()
        fn = html[html.index("async function refreshCards"):html.index("// Coming back to a tab left open")]
        assert "?only=${batch.map(encodeURIComponent).join(\",\")}" in fn
        assert 'fetch("/apply/admin/versions"' in fn
        assert "location.pathname + location.search" not in fn          # no more whole-page refetch
        assert 'data-scored="{{' in html and "of ${rows.length} scored" in fn

    def test_an_opened_cv_is_kept_by_the_browser_for_a_while(self):
        src = Path(ap.__file__).read_text()
        assert '"Cache-Control": "private, max-age=600"' in src


class TestBootcampSchedule:
    """Everyone who has accepted a Bootcamp place sees the six Sunday sessions:
    the first two 1:15-4 pm, the rest 2-4 pm, each marked done / next / upcoming."""

    def _state(self, monkeypatch, now, programme=mb.M_QUANT_BOOTCAMP, response="accepted"):
        monkeypatch.setattr(ap, "_now", lambda: now)
        app = {"user_id": "u1", "status": ap.S_ACCEPTED, "programme": programme, "oxford_email": "jo@ox.ac.uk",
               "oxford_email_verified": True, **({"offer_response": {"response": response}} if response else {})}
        _flow_db(monkeypatch, applications={"u1": app}, users={"u1": {"username": "jo", "email": "jo@ox.ac.uk"}})
        return asyncio.run(ap.state(User(id="u1", username="jo")))

    def test_the_six_sessions_with_the_first_starting_early(self, monkeypatch):
        st = self._state(monkeypatch, dt.datetime(2026, 10, 22, 12, tzinfo=dt.timezone.utc))
        sched = st["bootcamp_schedule"]
        assert [s["date"] for s in sched] == ["2026-10-25", "2026-11-01", "2026-11-08", "2026-11-15", "2026-11-22", "2026-11-29"]
        assert sched[0]["time_label"] == "1:15–4 pm" and sched[0]["title"] == "Game + Introduction to Machine Learning"
        assert sched[1]["time_label"] == "1:15–4 pm"
        assert {s["time_label"] for s in sched[2:]} == {"2–4 pm"}
        assert sched[0]["date_label"] == "Sunday 25 October" and sched[0]["venue"] == "Gillis Lecture Theatre, Balliol College"
        assert [s["status"] for s in sched] == ["next"] + ["upcoming"] * 5

    def test_done_once_a_session_has_ended(self, monkeypatch):
        # The clocks go back that morning, so London is on GMT: 15:30 UTC is
        # 15:30 there (session 1 still on), 16:30 UTC is after it.
        st = self._state(monkeypatch, dt.datetime(2026, 10, 25, 15, 30, tzinfo=dt.timezone.utc))
        assert [s["status"] for s in st["bootcamp_schedule"]][:2] == ["next", "upcoming"]
        st = self._state(monkeypatch, dt.datetime(2026, 10, 25, 16, 30, tzinfo=dt.timezone.utc))
        assert [s["status"] for s in st["bootcamp_schedule"]][:3] == ["done", "next", "upcoming"]

    @pytest.mark.parametrize("programme,response", [(mb.M_QUANT_ANALYST, "accepted"), (mb.M_QUANT_BOOTCAMP, None),
                                                    (mb.M_QUANT_BOOTCAMP, "declined")])
    def test_only_for_accepted_bootcamp_places(self, monkeypatch, programme, response):
        st = self._state(monkeypatch, dt.datetime(2026, 10, 22, 12, tzinfo=dt.timezone.utc), programme, response)
        assert "bootcamp_schedule" not in st

    def test_the_page_shows_it(self):
        js = Path(ap.__file__).parent.joinpath("static", "apply.js").read_text()
        assert "state.bootcamp_schedule" in js and "apl-sched-row is-${x.status}" in js
        assert "function renderBootcamp(state)" in js and "Next session" in js


class TestReviewerMessages:
    """Any reviewer can email one applicant a message of their own, and add a
    personal note to the email a shortlist / accept / reject sends."""

    def _db(self, monkeypatch, status=ap.S_SUBMITTED):
        return _flow_db(monkeypatch,
                        applications={"u1": {"user_id": "u1", "username": "jo", "full_name": "Jo Bloggs", "status": status,
                                             "programme": mb.M_QUANT_BOOTCAMP, "email": "jo@gmail.com",
                                             "oxford_email": "jo@keble.ox.ac.uk", "oxford_email_verified": True}},
                        users={"u1": {"username": "jo", "email": "jo@gmail.com"},
                               "r1": {"username": "haole", "full_name": "Hao Le", "membership": mb.M_QUANT_ANALYST}})

    REVIEWER = User(id="r1", username="haole")

    def test_a_reviewer_messages_an_applicant(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        out = asyncio.run(ap.message_applicant("u1", ap.ApplicantMessage(
            message="Could you bring your CV on Sunday?\n\nThanks <3", subject="  About Sunday "), self.REVIEWER))
        mail = sent[-1]
        assert "jo@keble.ox.ac.uk" in mail["to"] and "jo@gmail.com" in mail["to"] and out["sent_to"] == mail["to"]
        assert mail["subject"] == "About Sunday"
        assert "<p>Hi Jo,</p>" in mail["body_html"] and "<p>Could you bring your CV on Sunday?</p>" in mail["body_html"]
        assert "Thanks &lt;3" in mail["body_html"] and "<p>Hao Le<br>Oxford Alpha Fund</p>" in mail["body_html"]
        logged = fake_db.collections[ap.COLLECTION]["u1"]["messages"]
        assert logged[-1]["by_name"] == "Hao Le" and logged[-1]["subject"] == "About Sunday"

    def test_default_subject_and_empty_or_long_messages(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        asyncio.run(ap.message_applicant("u1", ap.ApplicantMessage(message="Hello"), self.REVIEWER))
        assert sent[-1]["subject"] == ap.MESSAGE_SUBJECT_DEFAULT
        for bad in ("   ", "x" * (ap.APPLICANT_MESSAGE_MAX + 1)):
            with pytest.raises(HTTPException):
                asyncio.run(ap.message_applicant("u1", ap.ApplicantMessage(message=bad), self.REVIEWER))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.message_applicant("nobody", ap.ApplicantMessage(message="Hi"), self.REVIEWER))
        assert exc.value.status_code == 404

    @pytest.mark.parametrize("status,decision", [(ap.S_SUBMITTED, "shortlist"), (ap.S_SUBMITTED, "reject"),
                                                 (ap.S_SHORTLISTED, "accept")])
    def test_a_decision_email_carries_the_reviewers_note(self, monkeypatch, status, decision):
        fake_db, sent, _ = self._db(monkeypatch, status=status)
        asyncio.run(ap.decide("u1", ap.Decision(decision=decision, message="Great interview!\nSee you Sunday."), self.REVIEWER))
        body = sent[-1]["body_html"]
        assert "A note from Hao Le" in body and "<p>Great interview!<br>See you Sunday.</p>" in body
        assert fake_db.collections[ap.COLLECTION]["u1"]["decision_message"]["text"] == "Great interview!\nSee you Sunday."

    def test_no_note_means_the_usual_email(self, monkeypatch):
        fake_db, sent, _ = self._db(monkeypatch)
        asyncio.run(ap.decide("u1", ap.Decision(decision="shortlist"), self.REVIEWER))
        assert "A note from" not in sent[-1]["body_html"]
        assert "decision_message" not in fake_db.collections[ap.COLLECTION]["u1"]

    def test_the_card_has_the_note_box_the_email_form_and_the_history(self, monkeypatch):
        self._db(monkeypatch)
        asyncio.run(ap.message_applicant("u1", ap.ApplicantMessage(message="Hello there", subject="Hi"), self.REVIEWER))
        from starlette.requests import Request
        request = Request({"type": "http", "method": "GET", "path": "/apply/admin", "headers": [],
                           "query_string": b"", "server": ("t", 80), "scheme": "http", "root_path": ""})
        html = asyncio.run(ap.admin_applications(request, User(id="r1", username="haole"))).body.decode()
        assert 'id="dnote-u1"' in html and "sendMessage(&#34;u1&#34;, this)" in html
        assert "Email Jo · 1 sent" in html and "Hello there" in html
        assert "body: JSON.stringify({ decision, message: note || null })" in html
        assert "Anything typed and not yet sent" in html and "if (el && !el.value) el.value = value;" in html


class TestOxfordEmailCodeLimits:
    """A 6-digit code can't be ground down: wrong guesses and new codes are
    capped per application per day, and parallel guesses are counted."""

    def _setup(self, monkeypatch):
        fake_db, sent, _ = _flow_db(monkeypatch, users={"u1": {
            "username": "jo", "email": "someone@gmail.com", "membership": mb.M_PUBLIC, "cv_blob_path": "cvs/u1.pdf"}})
        user = User(id="u1", username="jo")
        asyncio.run(ap.start_application(ap.StartApplication(confirms_one_track=True,
            programme=mb.M_QUANT_BOOTCAMP, oxford_email="jo@merton.ox.ac.uk", confirms_oxford_student=True), user))
        return fake_db, sent, user

    def test_parallel_guesses_are_all_counted(self, monkeypatch):
        fake_db, sent, user = self._setup(monkeypatch)

        async def burst():
            return await asyncio.gather(*[ap.verify_email(ap.EmailCode(code=f"{i:06d}"), user) for i in range(40)],
                                        return_exceptions=True)
        results = asyncio.run(burst())
        refused = [r for r in results if isinstance(r, HTTPException)]
        assert len(refused) >= 39
        assert fake_db.collections["applications"]["u1"]["oxford_email_check"]["tries"] == ap.EMAIL_CODE_MAX_TRIES

    def test_new_codes_and_wrong_guesses_are_capped_per_day(self, monkeypatch):
        fake_db, sent, user = self._setup(monkeypatch)
        app_doc = fake_db.collections["applications"]["u1"]
        app_doc["email_code_log"]["sends"] = [ap._now()] * ap.EMAIL_CODE_SENDS_PER_DAY
        app_doc["oxford_email_check"]["sent_at"] = ap._now() - dt.timedelta(minutes=5)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.resend_email_code(user))
        assert exc.value.status_code == 429
        app_doc["email_code_log"]["wrong"] = [ap._now()] * ap.EMAIL_CODE_WRONG_PER_DAY
        with pytest.raises(HTTPException) as exc:
            asyncio.run(ap.verify_email(ap.EmailCode(code="000000"), user))
        assert exc.value.status_code == 429



class TestUnprovenOxfordEmail:
    def test_an_unconfirmed_address_doesnt_lock_out_its_owner_or_get_mail(self, monkeypatch):
        from tests.fakefs import FakeFirestore
        from app import auth, db as db_module
        db = FakeFirestore()
        db.put("applications/squatter", {"oxford_email": "victim@merton.ox.ac.uk", "oxford_email_verified": False,
                                          "email": "squatter@gmail.com"})
        db.put("applications/legacy", {"oxford_email": "old@keble.ox.ac.uk"})          # from before codes
        monkeypatch.setattr(db_module, "db", db)
        assert asyncio.run(auth.application_using_email("victim@merton.ox.ac.uk")) is None
        assert asyncio.run(auth.application_using_email("old@keble.ox.ac.uk")) == "legacy"
        assert ap._all_applicant_addresses(db.peek("applications/squatter")) == ["squatter@gmail.com"]
