"""Email status sync: what counts as an application email, who it's from, and how it moves the tracker."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from gradient.config import settings
from gradient.db import init_db, session_scope, utcnow
from gradient.models import Application, Job, MailEvent
from gradient.owner.mailsync import Mail, apply_mail, classify_mail, extract_company, extract_role


@pytest.fixture(autouse=True)
def clean():
    init_db()
    with session_scope() as s:
        for model in (MailEvent, Application, Job):
            s.execute(delete(model))
    yield


@pytest.mark.parametrize("subject,body,kind", [
    ("Thank you for applying to Sarvam AI!", "We will review your application.", "applied"),
    ("Your application was sent to Razorpay", "", "applied"),
    ("Update on your application", "Thank you for your interest. Unfortunately, we have decided to move forward with other candidates.", "rejected"),
    ("Next steps: Interview with Postman", "We'd love to schedule a call for the ML Engineer role.", "interview"),
    ("Krutrim | Online assessment", "Please complete the HackerRank coding challenge for this position.", "assessment"),
    ("Offer letter", "We are delighted to extend an offer for the position of ML Engineer.", "offer"),
    ("10 new jobs for you: Machine Learning Engineer", "Apply now to these jobs. Acme is hiring.", None),
    ("Your order has shipped", "Unfortunately your package is delayed.", None),
])
def test_classify(subject, body, kind):
    assert classify_mail(subject, body) == kind


@pytest.mark.parametrize("subject,body,sender,company", [
    ("Thank you for applying to Sarvam AI!", "", "Sarvam AI Recruiting <no-reply@ashbyhq.com>", "Sarvam AI"),
    ("Next steps: Interview with Postman", "", "Priya <priya@postman.com>", "Postman"),
    ("Re: Your application", "", "Ankit Sharma <ankit@cred.club>", "Cred"),
    ("Indeed Application: Junior Data Scientist", "Junior Data Scientist - Fractal Analytics  Bengaluru", "Indeed <x@indeed.com>", "Fractal Analytics"),
    ("Your application", "", "LinkedIn <jobs-noreply@linkedin.com>", None),
])
def test_company(subject, body, sender, company):
    assert extract_company(subject, body, sender) == company


def test_role():
    assert extract_role("Update", "your interest in the AI Engineer position at Glean") == "AI Engineer"


def _mail(key, subject, body, sender, days_ago=0):
    return Mail(key, subject, sender, utcnow() - timedelta(days=days_ago), body)


def test_emails_move_a_queued_role_forward_and_never_back():
    now = utcnow()
    with session_scope() as s:
        j = Job(source="greenhouse", source_key="greenhouse:postman", source_kind="ats", source_job_id="1", fingerprint="f",
                title="ML Engineer", company="Postman", url="https://x", role_family="ML Engineer", status="open",
                first_seen_at=now, last_seen_at=now)
        s.add(j)
        s.flush()
        s.add(Application(job_id=j.id, status="approved", queued_on="2026-12-01", created_at=now, updated_at=now))
    with session_scope() as s:
        stats = apply_mail(s, [
            _mail("a", "Thank you for applying to Postman", "", "Postman <no-reply@greenhouse.io>", 5),
            _mail("b", "Interview with Postman", "We'd like to schedule an interview for the ML Engineer role.", "Priya <p@postman.com>", 2),
            _mail("c", "Thanks for your application to Postman", "", "Postman <no-reply@greenhouse.io>", 1),  # late duplicate confirmation
        ])
    assert stats["created"] == 0 and stats["updated"] == 2
    with session_scope() as s:
        a = s.scalars(select(Application)).one()
        assert a.status == "interview" and a.last_email_kind == "applied" and a.applied_at is not None
        assert s.scalar(select(MailEvent).where(MailEvent.message_key == "b")).application_id == a.id
    with session_scope() as s:  # the same messages again (overlapping sync windows) change nothing
        again = apply_mail(s, [_mail("b", "Interview with Postman", "schedule an interview", "p@postman.com")])
    assert again["job_mails"] == 0


def test_unknown_company_creates_a_tracked_application_and_rejection_is_final():
    with session_scope() as s:
        apply_mail(s, [_mail("x", "Thank you for applying to Glean", "", "Glean <no-reply@greenhouse.io>", 3)])
        apply_mail(s, [_mail("y", "Your application to Glean", "Unfortunately we will not be moving forward.", "Glean <no-reply@greenhouse.io>", 1),
                       _mail("z", "Glean: schedule a call", "Would love to chat about the role", "Glean <no-reply@greenhouse.io>", 0)])
    with session_scope() as s:
        a = s.scalars(select(Application)).one()
        assert (a.origin, a.company, a.job_id, a.status) == ("email", "Glean", None, "rejected")


def test_silence_becomes_ghosted():
    old = utcnow() - timedelta(days=settings.ghost_after_days + 2)
    with session_scope() as s:
        s.add(Application(job_id=None, origin="manual", company="Quiet Co", status="applied", queued_on="2026-11-01",
                          created_at=old, updated_at=old, applied_at=old))
    with session_scope() as s:
        assert apply_mail(s, [])["ghosted"] == 1


def test_manual_add_and_tracker(monkeypatch):
    monkeypatch.setattr(settings, "admin_token", "s3cret-test")
    from gradient.api.app import app

    with TestClient(app) as c:
        c.headers["X-Admin-Token"] = "s3cret-test"
        r = c.post("/api/owner/applications", json={"company": "Sprinklr", "title": "Data Scientist", "status": "applied",
                                                    "applied_on": "2026-12-10"})
        assert r.status_code == 200 and r.json()["origin"] == "manual" and r.json()["job"]["company"] == "Sprinklr"
        aid = r.json()["id"]
        with session_scope() as s:
            apply_mail(s, [_mail("m1", "Sprinklr | Online assessment", "Complete the HackerRank test for Data Scientist", "Sprinklr <hr@sprinklr.com>")])
        t = c.get("/api/owner/queue?view=tracker").json()
        row = next(i for i in t["items"] if i["id"] == aid)
        assert row["status"] == "assessment" and row["emails"][0]["kind"] == "assessment"
        assert t["counts"]["assessment"] == 1
        assert c.post(f"/api/owner/applications/{aid}/tailor").status_code == 409  # nothing to tailor to
        assert c.get("/api/owner/mail").json()["configured"] in (True, False)
        assert c.delete(f"/api/owner/applications/{aid}").status_code == 200
        assert c.post("/api/owner/applications", json={"company": "X", "url": "javascript:alert(1)"}).status_code == 422


def test_fetch_parses_gmail_messages_read_only(monkeypatch):
    from gradient.owner import mailsync

    raw = (b"Message-ID: <abc@mail>\r\nFrom: =?utf-8?q?Glean_Talent?= <no-reply@greenhouse.io>\r\nSubject: Thank you for applying to Glean\r\n"
           b"Date: Mon, 14 Dec 2026 10:00:00 +0000\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
           b"<html><style>p{}</style><p>Thanks for your application for the <b>AI Engineer</b> role.</p></html>")
    calls = []

    class FakeImap:
        def __init__(self, *a, **k): pass
        def login(self, u, p): calls.append("login")
        def select(self, box, readonly=False):
            calls.append(("select", box, readonly))
            return ("OK", [b"1"])
        def search(self, charset, *criteria):
            calls.append(criteria)
            return ("OK", [b"1"])
        def fetch(self, mid, what):
            assert "PEEK" in what  # never marks mail as read
            return ("OK", [(b"1 (BODY[]<0> {100}", raw), b")"])
        def logout(self): pass

    monkeypatch.setattr(mailsync.imaplib, "IMAP4_SSL", FakeImap)
    monkeypatch.setattr(settings, "smtp_user", "me@example.com")
    monkeypatch.setattr(settings, "smtp_password", "x")
    mails = mailsync.fetch_mail(4)
    assert len(mails) == 1 and mails[0].sender.startswith("Glean Talent") and "AI Engineer role" in mails[0].body
    assert calls[1][2] is True and calls[2][0] == "X-GM-RAW"
    with session_scope() as s:
        out = mailsync.run_mail_sync(s)
    assert out["ok"] and out["created"] == 1
