"""Owner-only API: apply queue, CV tailoring, application tracker and scrape-now.

Every route needs the X-Admin-Token header to equal GRADIENT_ADMIN_TOKEN. With no token
configured the whole router answers 404, so a fresh deploy exposes nothing.
"""

import asyncio
import hmac
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..config import settings
from ..db import aware, session_scope, utcnow
from ..domain.matching import match_jobs
from ..models import Application, Job, MailEvent, Outreach, ScrapeRun
from ..owner import github
from ..owner.mailsync import last_sync, run_mail_sync
from ..owner.notify import owner_profile
from ..ingest.base import Http
from ..owner.prepare import build_packet, greenhouse_questions
from ..owner.queue import build_queue, lane_for, today_ist
from ..owner.tailor import TailorError, load_master, tailor
from ..search_index import ensure_index

_failures: deque = deque()


def require_owner(request: Request, x_admin_token: str | None = Header(default=None)) -> None:
    if not settings.admin_token:
        raise HTTPException(404, "Not found")
    now = time.monotonic()
    while _failures and now - _failures[0] > 600:
        _failures.popleft()
    if len(_failures) >= 20:  # global brake on guessing: 20 bad tokens per 10 minutes
        raise HTTPException(429, "Too many failed attempts; wait 10 minutes")
    if not x_admin_token or not hmac.compare_digest(x_admin_token.encode(), settings.admin_token.encode()):
        _failures.append(now)
        raise HTTPException(401, "Wrong owner password")


router = APIRouter(prefix="/api/owner", dependencies=[Depends(require_owner)])

STATUSES = ("queued", "ready", "approved", "applied", "skipped", "assessment", "interview", "offer", "rejected", "ghosted")
SENT = ("applied", "assessment", "interview", "offer", "rejected", "ghosted")


def _iso(dt):
    dt = aware(dt)
    return dt.isoformat() if dt else None


def _app_out(a: Application, j: Job | None) -> dict:
    return {
        "id": a.id, "job_id": a.job_id, "lane": a.lane, "status": a.status, "score": a.score, "reasons": a.reasons,
        "queued_on": a.queued_on, "applied_at": _iso(a.applied_at), "follow_up_at": _iso(a.follow_up_at),
        "notes": a.notes, "tailored": bool(a.tailored), "packet": a.packet,
        "origin": a.origin or "queue", "last_email_at": _iso(a.last_email_at), "last_email_kind": a.last_email_kind,
        "job": {"id": None, "title": a.title or "(role not given)", "company": a.company or "?", "url": a.url, "location": None,
                "city": None, "country": None, "work_mode": None, "status": None, "trust_label": None, "source": a.origin,
                "live_since": None} if j is None else {
            "id": j.id, "title": j.title, "company": j.company, "url": j.url, "location": j.location_raw,
            "city": j.city, "country": j.country, "work_mode": j.work_mode, "status": j.status,
            "trust_label": j.trust_label, "source": j.source, "live_since": _iso(j.posted_at or j.first_seen_at),
        },
    }


@router.get("/me")
def me():
    return {"ok": True, "features": {"scrape_button": bool(settings.github_token), "tailoring": bool(settings.groq_api_key),
                                     "master_cv": bool(settings.master_cv_json or (settings.profile_file.parent / "master_cv.json").exists()),
                                     "profile": owner_profile() is not None},
            "daily_cap": settings.daily_apply_cap}


# ---------------------------------------------------------------- scrape now


@router.post("/scrape")
def scrape_now():
    try:
        current = github.latest_scrape_run()
        if current and current["status"] in ("queued", "in_progress", "waiting", "pending"):
            return {"started": False, "reason": "A sweep is already running", "run": current}
        github.dispatch_scrape()
    except github.GitHubError as exc:
        raise HTTPException(502, str(exc))
    return {"started": True}


@router.get("/scrape")
def scrape_status():
    with session_scope() as s:
        recent = s.scalars(select(ScrapeRun).where(ScrapeRun.finished_at.is_not(None)).order_by(ScrapeRun.id.desc()).limit(5)).all()
        durations = [r.stats.get("duration_s") for r in recent if r.stats and r.stats.get("duration_s")]
        last = recent[0] if recent else None
        last_out = {"id": last.id, "finished_at": _iso(last.finished_at), "status": last.status,
                    "kept": last.stats.get("kept"), "new": last.stats.get("new")} if last else None
    # The workflow spends ~2 min on setup and pip install before the sweep itself starts.
    expected = int(sum(durations) / len(durations) + 120) if durations else 15 * 60
    run, error = None, None
    try:
        run = github.latest_scrape_run()
    except github.GitHubError as exc:
        error = str(exc)
    eta = None
    if run and run["status"] != "completed":
        started = datetime.fromisoformat((run["started_at"] or run["created_at"]).replace("Z", "+00:00"))
        eta = max(30, expected - int((utcnow() - started).total_seconds()))
    return {"run": run, "expected_seconds": expected, "eta_seconds": eta, "last_sweep": last_out, "error": error}


# ---------------------------------------------------------------- queue + tracker


@router.get("/queue")
def queue(view: str = "today"):
    day = today_ist()
    with session_scope() as s:
        q = select(Application)
        if view == "today":
            q = q.where(Application.queued_on == day, Application.status == "queued")
        elif view == "tracker":
            q = q.where(Application.status.not_in(["queued", "ready", "approved", "skipped"]))
        elif view == "backlog":
            q = q.where(Application.status == "queued", Application.queued_on < day)
        apps = s.scalars(q.order_by(Application.score.desc()).limit(300)).all()
        jobs = {j.id: j for j in s.scalars(select(Job).where(Job.id.in_([a.job_id for a in apps if a.job_id])))} if apps else {}
        counts = dict(s.execute(select(Application.status, func.count()).group_by(Application.status)).all())
        today_n = s.scalar(select(func.count()).select_from(Application).where(Application.queued_on == day)) or 0
        items = [_app_out(a, jobs.get(a.job_id)) for a in apps]
        if view == "tracker" and apps:
            mails: dict[int, list] = {}
            for e in s.scalars(select(MailEvent).where(MailEvent.application_id.in_([a.id for a in apps]))
                               .order_by(MailEvent.received_at.desc())):
                mails.setdefault(e.application_id, []).append({"kind": e.kind, "subject": e.subject, "at": _iso(e.received_at)})
            for it in items:
                it["emails"] = mails.get(it["id"], [])[:6]
            # Most recent activity first: that's what needs a reply.
            items.sort(key=lambda it: it["last_email_at"] or it["applied_at"] or "", reverse=True)
    sent = sum(counts.get(k, 0) for k in SENT)
    replies = counts.get("assessment", 0) + counts.get("interview", 0) + counts.get("offer", 0)
    return {"day": day, "items": items, "counts": counts, "queued_today": today_n, "cap": settings.daily_apply_cap,
            "callback_rate": round(100 * replies / sent, 1) if sent else None, "applied_total": sent}


@router.post("/queue/build")
async def queue_build():
    profile = owner_profile()
    if not profile:
        raise HTTPException(409, "No owner profile on the server (GRADIENT_PROFILE_JSON)")

    def run():
        with session_scope() as s:
            return len(build_queue(s, profile))

    return {"added": await asyncio.to_thread(run)}


class AppPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(" + "|".join(STATUSES) + ")$")
    notes: str | None = Field(default=None, max_length=4000)
    follow_up_days: int | None = Field(default=None, ge=0, le=60)


@router.patch("/applications/{app_id}")
def update_application(app_id: int, patch: AppPatch):
    with session_scope() as s:
        a = s.get(Application, app_id)
        if a is None:
            raise HTTPException(404, "Not found")
        now = utcnow()
        if patch.status:
            if patch.status == "applied" and a.status != "applied":
                a.applied_at = now
                a.follow_up_at = now + timedelta(days=7)  # nudge the recruiter after a week of silence
            a.status = patch.status
        if patch.notes is not None:
            a.notes = patch.notes
        if patch.follow_up_days is not None:
            a.follow_up_at = now + timedelta(days=patch.follow_up_days)
        a.updated_at = now
        return _app_out(a, s.get(Job, a.job_id) if a.job_id else None)


class ManualApp(BaseModel):
    company: str = Field(min_length=1, max_length=200)
    title: str | None = Field(default=None, max_length=300)
    url: str | None = Field(default=None, max_length=1000, pattern=r"^https?://")
    status: str = Field(default="applied", pattern="^(" + "|".join(SENT) + ")$")
    applied_on: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    notes: str | None = Field(default=None, max_length=4000)


@router.post("/applications")
def add_application(body: ManualApp):
    """Track a role applied to anywhere (LinkedIn Easy Apply, a referral, a company site)."""
    now = utcnow()
    when = datetime.fromisoformat(body.applied_on).replace(hour=6, tzinfo=timezone.utc) if body.applied_on else now
    with session_scope() as s:
        a = Application(job_id=None, origin="manual", company=body.company.strip(), title=(body.title or "").strip() or None,
                        url=body.url, status=body.status, lane="direct", score=0, reasons={}, notes=body.notes,
                        queued_on=(when + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d"), created_at=now, updated_at=now,
                        applied_at=when, follow_up_at=when + timedelta(days=7) if body.status == "applied" else None)
        s.add(a)
        s.flush()
        return _app_out(a, None)


@router.delete("/applications/{app_id}")
def delete_application(app_id: int):
    """Only rows added by hand or from email; queue rows are skipped instead, so the cap stays honest."""
    with session_scope() as s:
        a = s.get(Application, app_id)
        if a is None:
            raise HTTPException(404, "Not found")
        if a.job_id is not None:
            raise HTTPException(409, "Queue items can't be deleted; mark them skipped")
        s.delete(a)
    return {"deleted": app_id}


@router.get("/mail")
def mail_status():
    with session_scope() as s:
        events = s.scalars(select(MailEvent).order_by(MailEvent.received_at.desc()).limit(40)).all()
        return {"configured": bool(settings.smtp_user and settings.smtp_password), "last_sync": last_sync(s),
                "events": [{"id": e.id, "kind": e.kind, "company": e.company, "role": e.role, "subject": e.subject,
                            "at": _iso(e.received_at), "application_id": e.application_id} for e in events]}


@router.post("/mail/sync")
async def mail_sync():
    def run():
        with session_scope() as s:
            return run_mail_sync(s)

    result = await asyncio.to_thread(run)
    if not result.get("ok"):
        raise HTTPException(409 if "No Gmail" in result.get("reason", "") else 502, result.get("reason", "Sync failed"))
    return result


@router.post("/jobs/{job_id}/save")
def save_job(job_id: int):
    """Add any job to the queue by hand (not counted against the automatic daily cap's ranking)."""
    with session_scope() as s:
        j = s.get(Job, job_id)
        if j is None:
            raise HTTPException(404, "Job not found")
        existing = s.scalar(select(Application).where(Application.job_id == job_id))
        if existing:
            return _app_out(existing, j)
        lane, score, reasons = "tailor", 0, {}
        profile = owner_profile()
        if profile:
            ensure_index(s)
            m = next((m for m in match_jobs(profile, limit=5000, min_trust=0) if m["job_id"] == job_id), None)
            if m:
                lane = lane_for(m) or "tailor"
                score = m["score"]
                reasons = {k: m[k] for k in ("breakdown", "matched_skills", "missing_skills", "why")}
        now = utcnow()
        a = Application(job_id=job_id, lane=lane, status="queued", score=score, reasons=reasons,
                        queued_on=today_ist(now), created_at=now, updated_at=now, notes="Saved by hand")
        s.add(a)
        s.flush()
        return _app_out(a, j)


# ---------------------------------------------------------------- CV tailoring


@router.post("/applications/{app_id}/tailor")
async def tailor_cv(app_id: int):
    with session_scope() as s:
        a = s.get(Application, app_id)
        if a is None:
            raise HTTPException(404, "Not found")
        j = s.get(Job, a.job_id) if a.job_id else None
        if j is None:
            raise HTTPException(409, "This role was added by hand or from email, so there is no job description to tailor to")
        job = {"title": j.title, "company": j.company, "description": j.description, "skills": j.skills}
    try:
        master = load_master()
        result = await asyncio.to_thread(tailor, master, job)
    except TailorError as exc:
        raise HTTPException(503, str(exc))
    with session_scope() as s:
        a = s.get(Application, app_id)
        a.tailored = {**result, "created_at": utcnow().isoformat()}
        a.updated_at = utcnow()
    return {"master": master, **result}


@router.get("/applications/{app_id}/tailored")
def get_tailored(app_id: int):
    with session_scope() as s:
        a = s.get(Application, app_id)
        if a is None or not a.tailored:
            raise HTTPException(404, "Not tailored yet")
        data = a.tailored
    try:
        master = load_master()
    except TailorError as exc:
        raise HTTPException(503, str(exc))
    return {"master": master, **data}


@router.get("/applications/{app_id}/cv.pdf")
def cv_pdf(app_id: int, which: str = "tailored"):
    from ..owner.cvpdf import render

    with session_scope() as s:
        a = s.get(Application, app_id)
        if a is None:
            raise HTTPException(404, "Not found")
        j = s.get(Job, a.job_id) if a.job_id else None
        tailored = a.tailored
        company = j.company if j else (a.company or "job")
    try:
        cv = tailored["cv"] if which == "tailored" and tailored else load_master()
    except TailorError as exc:
        raise HTTPException(503, str(exc))
    safe = "".join(c for c in company if c.isalnum())[:30] or "job"
    name = "".join(c for c in cv.get("name", "CV") if c.isalnum()) or "CV"
    return Response(render(cv), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}_CV_{safe}.pdf"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------- prepare + approve in batches
# Nothing is submitted by the server. A batch is prepared (queued -> ready), the owner reviews
# the exact roles and approves them (ready -> approved), and scripts/apply_assist.py fills the
# approved forms in a visible browser, leaving Submit and any CAPTCHA/login to the owner.

PREPARE_MAX = 35


class PrepareIn(BaseModel):
    ids: list[int] | None = None
    limit: int = Field(default=10, ge=1, le=PREPARE_MAX)
    tailor: bool = True


@router.post("/queue/prepare")
async def queue_prepare(body: PrepareIn):
    with session_scope() as s:
        q = select(Application).where(Application.status == "queued")
        q = q.where(Application.id.in_(body.ids)) if body.ids else q.order_by(Application.score.desc())
        ids = list(s.scalars(q.with_only_columns(Application.id).limit(body.limit)))
    try:
        master = load_master()
    except TailorError as exc:
        raise HTTPException(503, str(exc))
    http = Http(max_concurrency=4, per_host=2)
    done, warnings = [], []
    for app_id in ids:
        with session_scope() as s:
            a = s.get(Application, app_id)
            j = s.get(Job, a.job_id)
            tailored = a.tailored
            job = {"title": j.title, "company": j.company, "description": j.description, "skills": j.skills}
        if tailored is None and body.tailor and settings.groq_api_key:
            try:
                tailored = {**await asyncio.to_thread(tailor, master, job), "created_at": utcnow().isoformat()}
            except TailorError as exc:
                warnings.append(f"{job['company']}: CV not tailored ({exc}); the master CV will be used")
        with session_scope() as s:
            a = s.get(Application, app_id)
            j = s.get(Job, a.job_id)
            src, _, slug = (j.source_key or "").partition(":")
            questions = await greenhouse_questions(http, slug, j.source_job_id) if src == "greenhouse" else None
            a.tailored = tailored
            a.packet = build_packet(master, j, tailored, questions)
            a.status, a.updated_at = "ready", utcnow()
            done.append(_app_out(a, j))
    return {"prepared": done, "warnings": warnings}


@router.get("/batch")
def batch(status: str = "ready"):
    if status not in ("ready", "approved"):
        raise HTTPException(400, "status must be ready or approved")
    with session_scope() as s:
        rows = s.execute(select(Application, Job).join(Job, Job.id == Application.job_id)
                         .where(Application.status == status).order_by(Application.score.desc())).all()
        return {"items": [_app_out(a, j) for a, j in rows]}


class ApproveIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=PREPARE_MAX)


@router.post("/batch/approve")
def batch_approve(body: ApproveIn):
    """The owner's yes for these exact roles. Only ready packets can be approved."""
    with session_scope() as s:
        apps = list(s.scalars(select(Application).where(Application.id.in_(body.ids), Application.status == "ready")))
        for a in apps:
            a.status, a.updated_at = "approved", utcnow()
        return {"approved": [a.id for a in apps]}


# ---------------------------------------------------------------- cold outreach

OUTREACH_DAILY_TARGET = 20
OUTREACH_STATUSES = ("sent", "replied", "call", "no-reply", "bounced")


def _domain(website: str | None) -> str | None:
    if not website:
        return None
    host = website.split("//", 1)[-1].split("/", 1)[0].lower()
    return host[4:] if host.startswith("www.") else host or None


def email_guesses(name: str, domain: str | None) -> list[str]:
    """Common work-email formats at small startups. Unverified guesses: the page labels them so."""
    if not domain:
        return []
    parts = [p for p in "".join(c if c.isalpha() or c == " " else " " for c in name.lower()).split() if p]
    if not parts:
        return []
    first, last = parts[0], parts[-1] if len(parts) > 1 else ""
    out = [f"{first}@{domain}"]
    if last:
        out += [f"{first}.{last}@{domain}", f"{first}{last[0]}@{domain}", f"{first[0]}{last}@{domain}"]
    return out


@router.get("/funded/{event_id}/contacts")
def funded_contacts(event_id: int):
    from ..models import FundingEvent, Person

    with session_scope() as s:
        e = s.get(FundingEvent, event_id)
        if e is None:
            raise HTTPException(404, "Not found")
        domain = _domain(e.website)
        people = [{"name": p.name, "title": p.title, "linkedin_url": p.linkedin_url, "x_url": p.x_url,
                   "emails": email_guesses(p.name, domain)} for p in s.scalars(select(Person).where(Person.company_key == e.company_key))]
        sent = {o.person for o in s.scalars(select(Outreach).where(Outreach.kind == "funding", Outreach.ref_id == event_id))}
    for p in people:
        p["contacted"] = p["name"] in sent
    return {"company": e.company, "domain": domain, "people": people,
            "generic": [f"founders@{domain}", f"hello@{domain}", f"careers@{domain}"] if domain else []}


class OutreachIn(BaseModel):
    company: str = Field(max_length=200)
    person: str = Field(max_length=200)
    email: str | None = Field(default=None, max_length=300)
    kind: str = Field(pattern="^(funding|post|job)$")
    ref_id: int | None = None
    notes: str | None = Field(default=None, max_length=4000)


class OutreachPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(" + "|".join(OUTREACH_STATUSES) + ")$")
    notes: str | None = Field(default=None, max_length=4000)


def _outreach_out(o: Outreach) -> dict:
    return {"id": o.id, "company": o.company, "person": o.person, "email": o.email, "kind": o.kind, "ref_id": o.ref_id,
            "status": o.status, "sent_on": o.sent_on, "notes": o.notes, "created_at": _iso(o.created_at)}


@router.get("/outreach")
def outreach_list():
    day = today_ist()
    with session_scope() as s:
        rows = s.scalars(select(Outreach).order_by(Outreach.id.desc()).limit(500)).all()
        items = [_outreach_out(o) for o in rows]
        counts = dict(s.execute(select(Outreach.status, func.count()).group_by(Outreach.status)).all())
        today_n = s.scalar(select(func.count()).select_from(Outreach).where(Outreach.sent_on == day)) or 0
    total = sum(counts.values())
    replies = counts.get("replied", 0) + counts.get("call", 0)
    return {"items": items, "counts": counts, "today": today_n, "target": OUTREACH_DAILY_TARGET,
            "reply_rate": round(100 * replies / total, 1) if total else None}


@router.post("/outreach")
def outreach_log(body: OutreachIn):
    now = utcnow()
    with session_scope() as s:
        o = Outreach(company=body.company, person=body.person, email=body.email, kind=body.kind, ref_id=body.ref_id,
                     notes=body.notes, status="sent", sent_on=today_ist(now), created_at=now, updated_at=now)
        s.add(o)
        s.flush()
        return _outreach_out(o)


@router.patch("/outreach/{oid}")
def outreach_update(oid: int, patch: OutreachPatch):
    with session_scope() as s:
        o = s.get(Outreach, oid)
        if o is None:
            raise HTTPException(404, "Not found")
        if patch.status:
            o.status = patch.status
        if patch.notes is not None:
            o.notes = patch.notes
        o.updated_at = utcnow()
        return _outreach_out(o)
