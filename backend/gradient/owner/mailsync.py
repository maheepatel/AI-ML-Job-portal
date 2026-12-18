"""Application status from the owner's Gmail: reads job-related mail over IMAP and moves the
tracker forward (applied -> assessment -> interview -> offer / rejected).

Same Gmail address + app password as the alert email (GRADIENT_SMTP_USER / _PASSWORD), so there
is no OAuth app to verify. Read-only: messages are fetched with BODY.PEEK (they stay unread),
and only the subject, sender, date and the detected status are stored, never the body.
"""

from __future__ import annotations

import email
import hashlib
import html
import imaplib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..db import aware, utcnow
from ..models import Application, Artifact, Job, MailEvent
from ..signals.parse import company_key

log = logging.getLogger("gradient.mailsync")

SYNC_ARTIFACT = "mail_sync"
MAX_MESSAGES = 300

# ---------------------------------------------------------------- classify (pure, tested)

_I = re.IGNORECASE
OFFER = re.compile(r"(pleased|delighted|happy|excited|thrilled) to (extend|offer you)|offer letter|extend (you )?an offer|formal offer|job offer", _I)
REJECTED = re.compile(
    r"unfortunately|not (to )?(be )?mov(e|ing) forward|decided to (pursue|proceed with|move forward with|go with) (other|another)"
    r"|will not be (moving|proceeding|progressing|taking)|not be progressing|regret to inform|position has (now )?been filled"
    r"|no longer (being )?consider|were not selected|not been selected|other candidates (whose|who)|unable to offer you"
    r"|won'?t be (moving|proceeding)|decided not to proceed|not (the )?right (fit|match)", _I)
INTERVIEW = re.compile(
    r"(schedule|book|set up|arrange|find) (a |an |your |the )?(time|call|chat|interview|conversation|meeting|slot)"
    r"|interview (invitation|invite|request|availability|confirmation|scheduled)|invite you (to|for) (an? )?(interview|call|chat|conversation)"
    r"|phone screen|screening call|next round|availability for (a|an) (call|interview|chat)|calendly\.com|goodtime\.io"
    r"|would love to (chat|talk|speak|connect)|move (you )?forward to the next|like to move forward with your (application|candidacy)"
    r"|first[- ]round|technical interview|hiring manager (call|interview)", _I)
ASSESSMENT = re.compile(
    r"\bassessment\b|coding (challenge|test|exercise|round)|take[- ]home|hackerrank|codesignal|hackerearth|codility|testgorilla"
    r"|mettl|online test|technical (test|exercise|task)|complete (the|this|a) (test|challenge|task)", _I)
APPLIED = re.compile(
    r"thank(s| you) for (applying|your application|your interest in|submitting)|application (has been )?(received|submitted|confirmation)"
    r"|we('ve| have) received your application|your application (to|for|was sent|has been)|successfully (applied|submitted)"
    r"|application was (sent|viewed)|indeed application:|we got your application|received your resume", _I)
JOB_WORDS = re.compile(r"applica|apply|applied|candida|\brole\b|position|interview|recruit|hiring|opportunit|talent|career|resume|\bcv\b"
                       r"|hackerrank|codesignal|hackerearth|codility|testgorilla|mettl|coding (challenge|test|round)", _I)
# Alerts and newsletters mention all the right words but are not about the owner's applications.
NEWSLETTER = re.compile(
    r"job alert|jobs? (for you|you may|that match)|recommended (jobs|for you)|new jobs?( match| posted| in)|top job picks"
    r"|\bis hiring\b|\bare hiring\b|jobs near you|similar jobs|apply now to|people also viewed|weekly digest|newsletter", _I)

RANK = {"queued": 0, "ready": 0, "approved": 0, "skipped": 0, "applied": 1, "ghosted": 1,
        "assessment": 2, "interview": 3, "offer": 5, "rejected": 5}
KINDS = ("offer", "rejected", "interview", "assessment", "applied")


def classify_mail(subject: str, body: str) -> str | None:
    """offer > rejected > interview > assessment > applied; None when it isn't about an application."""
    text = f"{subject}\n{body[:5000]}"
    if not JOB_WORDS.search(text):
        return None
    strong_subject = APPLIED.search(subject) or INTERVIEW.search(subject) or REJECTED.search(subject) or OFFER.search(subject)
    if NEWSLETTER.search(text) and not strong_subject:
        return None
    for kind, rx in (("offer", OFFER), ("rejected", REJECTED), ("interview", INTERVIEW), ("assessment", ASSESSMENT), ("applied", APPLIED)):
        if rx.search(text):
            return kind
    return None


_NAME = r"([A-Z0-9][\w&.'\- ]{1,40}?)"
_END = r"(?=\s*(?:[!.,:;|()\-–—]|$|\s+for\s|\s+as\s|\s+-\s|\s+team\b|\s+careers?\b))"
_SUBJECT_CO = [
    re.compile(r"application was (?:sent|viewed) (?:to|by) " + _NAME + r"\s*$", _I),
    re.compile(r"(?i:applying|application|interest|applied) (?i:to|at|with|in) " + _NAME + _END),
    re.compile(r"(?:update|news|message|next steps) from " + _NAME + _END, _I),
    re.compile(r"(?:role|position|job|opportunity|interview|chat|call) (?:at|with) " + _NAME + _END, _I),
    re.compile(r"^" + _NAME + r"\s*[|:\-–—]\s*(?:your )?(?:application|interview|candidacy|next steps|thank|online|assessment|offer|update)", _I),
]
_BODY_CO = [
    re.compile(r"(?i:applying|application|interest) (?i:to|at|with|in joining) " + _NAME + _END),
    re.compile(r"(?i:role|position|opening|opportunity) (?i:at|with) " + _NAME + _END),
    re.compile(r"(?i:the|our) " + _NAME + r" (?i:recruiting|talent|hiring|people) (?i:team)"),
]
_SENDER_JUNK = re.compile(
    r"\b(recruiting|recruitment|recruiter|careers?|talent( acquisition)?|hiring( team)?|team|jobs|hr|people( ops)?|notifications?"
    r"|no[- ]?reply|do[- ]?not[- ]?reply|via \w+|from \w+|application(s)?|candidate experience)\b", _I)
GENERIC_SENDERS = {
    "linkedin", "indeed", "greenhouse", "lever", "workday", "myworkday", "ashby", "ashbyhq", "smartrecruiters", "naukri",
    "gmail", "googlemail", "outlook", "hotmail", "yahoo", "icims", "jobvite", "workable", "workablemail", "bamboohr",
    "recruitee", "breezy", "breezyhr", "teamtailor", "personio", "successfactors", "taleo", "oracle", "oraclecloud",
    "wellfound", "angellist", "instahyre", "cutshort", "hirist", "iimjobs", "foundit", "glassdoor", "ziprecruiter",
    "monster", "dice", "otta", "welcometothejungle", "jazzhr", "applytojob", "rippling", "gem", "calendly", "goodtime",
    "hackerrank", "codesignal", "hackerearth", "codility", "mettl", "testgorilla", "zoho", "keka", "darwinbox", "gradient",
}
_ROLE = [
    re.compile(r"indeed application:\s*(.{3,100})$", _I),
    re.compile(r"for the (.{3,90}?) (?:role|position|opening|job)\b", _I),
    re.compile(r"\bthe ([A-Z][\w/&+\- ]{2,70}?) (?:role|position|opening) (?:at|with)\b"),
    re.compile(r"(?:application|applying) for (?:the )?(?:position of |role of )?(.{3,90}?)(?=\s*(?:[.,!|\-–(]|\sat\s|\swith\s|$))", _I),
    re.compile(r"position of (.{3,90}?)(?=[.,!]|\sat\s|$)", _I),
]


def _clean_company(name: str | None) -> str | None:
    if not name:
        return None
    name = re.sub(r"\s+", " ", name).strip(" .,-|:'\"")
    name = re.sub(r"^(the)\s+", "", name, flags=_I)
    if len(name) < 2 or name.lower() in GENERIC_SENDERS or company_key(name) in GENERIC_SENDERS:
        return None
    if re.fullmatch(r"(us|our team|you|your|this|the team|a|an|them|next steps?|update|re|fwd?|reminder|action required|invitation"
                    r"|your application|application( update| status)?|important|interview|thank you|congratulations|hello|hi)", name, _I):
        return None
    return name[:200]


def extract_company(subject: str, body: str, sender: str) -> str | None:
    if m := re.match(r"indeed application:\s*(.+)$", subject, _I):  # body reads "<role> - <company>"
        if (b := re.search(re.escape(m.group(1).strip()) + r"\s*[-–—]\s*" + _NAME + r"(?=\s*(?:[-–—|,.(]|\s{2}|$|\s+[A-Z][a-z]+,))", body)) \
                and (c := _clean_company(b.group(1))):
            return c
    for rx in _SUBJECT_CO:
        if (m := rx.search(subject)) and (c := _clean_company(m.group(1))):
            return c
    for rx in _BODY_CO:
        if (m := rx.search(body[:3000])) and (c := _clean_company(m.group(1))):
            return c
    display, addr = parseaddr(sender)
    if m := re.search(r"\b(?:from|at|@)\s+([A-Z][\w&.]+(?: [A-Z][\w&.]+)?)\s*$", display):  # "Priya from Postman"
        if c := _clean_company(m.group(1)):
            return c
    stripped = re.sub(r"\s+", " ", _SENDER_JUNK.sub(" ", display)).strip(" @|,-–")
    from_display = _clean_company(stripped) if stripped and len(stripped.split()) <= 4 else None
    labels = (addr.rsplit("@", 1)[-1].lower() if "@" in addr else "").split(".")
    labels = labels[:-1] if len(labels) > 1 else []  # drop the TLD
    if len(labels) > 1 and labels[-1] in ("co", "com", "ac", "org", "net", "gov"):
        labels = labels[:-1]  # .co.in, .com.au
    base = labels[-1] if labels else ""
    if base and base not in GENERIC_SENDERS and len(base) > 1:
        # A company domain beats a display name that is just a recruiter's own name.
        return from_display if from_display and base in company_key(from_display) else base.capitalize()
    return from_display


def extract_role(subject: str, body: str) -> str | None:
    for text in (subject, body[:2000]):
        for rx in _ROLE:
            if m := rx.search(text):
                role = re.sub(r"\s+", " ", m.group(1)).strip(" .,-|:\"'")
                if 3 <= len(role) <= 100 and not re.search(r"\b(you|your|our|we|us)\b", role, _I):
                    return role
    return None


@dataclass
class Mail:
    key: str
    subject: str
    sender: str
    received_at: datetime
    body: str


# ---------------------------------------------------------------- IMAP


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _body_text(msg: email.message.Message) -> str:
    plain, rich = [], []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:
            continue
        (plain if ctype == "text/plain" else rich if ctype == "text/html" else []).append(text)
    text = "\n".join(plain) or re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", "\n".join(rich)))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()[:6000]


def fetch_mail(days: int) -> list[Mail]:
    """Job-ish messages from the last `days` days, newest last. Raises on login/connection errors."""
    imap = imaplib.IMAP4_SSL(settings.imap_host, 993, timeout=60)
    try:
        imap.login(settings.smtp_user, settings.smtp_password)
        # All Mail also catches mail that filters skip the inbox for; fall back if the name is localised.
        if imap.select('"[Gmail]/All Mail"', readonly=True)[0] != "OK":
            imap.select("INBOX", readonly=True)
        query = (f"newer_than:{days}d -from:me -category:promotions "
                 "(application OR applying OR applied OR interview OR assessment OR unfortunately OR candidacy OR offer OR recruiter)")
        typ, data = imap.search(None, "X-GM-RAW", f'"{query}"')
        if typ != "OK":
            typ, data = imap.search(None, "SINCE", (utcnow() - timedelta(days=days)).strftime("%d-%b-%Y"))
        ids = data[0].split()[-MAX_MESSAGES:] if data and data[0] else []
        out: list[Mail] = []
        for mid in ids:
            typ, parts = imap.fetch(mid, "(BODY.PEEK[]<0.80000>)")  # first 80 KB is plenty; PEEK keeps it unread
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple)), None)
            if typ != "OK" or not raw:
                continue
            msg = email.message_from_bytes(raw)
            try:
                received = parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc)
            except Exception:
                received = utcnow()
            subject, sender = _decode(msg.get("Subject")), _decode(msg.get("From"))
            ident = msg.get("Message-ID") or f"{subject}|{sender}|{received.isoformat()}"
            out.append(Mail(hashlib.sha1(ident.strip().encode("utf-8", "ignore")).hexdigest(), subject, sender, received, _body_text(msg)))
        return out
    finally:
        try:
            imap.logout()
        except Exception:
            pass


# ---------------------------------------------------------------- apply to the tracker


def _ist_day(dt: datetime) -> str:
    return (dt + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")


def _tokens(s: str | None) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(t) > 1 and t not in {"the", "and", "of", "for", "at", "in"}}


def _find_application(s: Session, company: str, role: str | None) -> Application | None:
    key = company_key(company)
    if len(key) < 2:
        return None
    apps = s.scalars(select(Application).where(Application.status != "skipped")).all()
    jobs = {j.id: j for j in s.scalars(select(Job).where(Job.id.in_([a.job_id for a in apps if a.job_id])))} if apps else {}
    best, best_score = None, -1.0
    for a in apps:
        j = jobs.get(a.job_id) if a.job_id else None
        ak = company_key((j.company if j else a.company) or "")
        if not ak or not (ak == key or (min(len(ak), len(key)) >= 4 and (ak.startswith(key) or key.startswith(ak)))):
            continue
        title = j.title if j else a.title
        overlap = len(_tokens(role) & _tokens(title)) / max(1, len(_tokens(role))) if role else 0.0
        recency = (aware(a.applied_at or a.updated_at) or utcnow()).timestamp() / 1e10  # tie-break: most recent
        score = overlap * 10 + (2 if RANK.get(a.status, 0) >= 1 else 0) + recency
        if score > best_score:
            best, best_score = a, score
    return best


def apply_mail(s: Session, mails: list[Mail]) -> dict:
    stats = {"scanned": len(mails), "job_mails": 0, "updated": 0, "created": 0, "unchanged": 0, "unmatched": 0}
    seen = set(s.scalars(select(MailEvent.message_key).where(MailEvent.message_key.in_([m.key for m in mails])))) if mails else set()
    own = (settings.smtp_user or "").lower()
    for m in sorted(mails, key=lambda x: x.received_at):
        if m.key in seen or (own and own in m.sender.lower()):
            continue
        kind = classify_mail(m.subject, m.body)
        if not kind:
            continue
        stats["job_mails"] += 1
        company = extract_company(m.subject, m.body, m.sender)
        role = extract_role(m.subject, m.body)
        app = _find_application(s, company, role) if company else None
        now = utcnow()
        if app is None and company:
            app = Application(job_id=None, origin="email", company=company, title=role, lane="direct", status=kind, score=0,
                              reasons={}, queued_on=_ist_day(m.received_at), created_at=now, updated_at=now,
                              applied_at=m.received_at, follow_up_at=m.received_at + timedelta(days=7) if kind == "applied" else None)
            s.add(app)
            s.flush()
            stats["created"] += 1
        elif app is None:
            stats["unmatched"] += 1
        else:
            current = app.status
            terminal = current in ("offer", "rejected")
            if not terminal and (RANK[kind] > RANK.get(current, 0) or (current == "ghosted" and kind != "applied")):
                app.status = kind
                if not app.applied_at:
                    app.applied_at = m.received_at
                if kind == "applied":
                    app.follow_up_at = m.received_at + timedelta(days=7)
                elif kind in ("interview", "assessment", "offer", "rejected"):
                    app.follow_up_at = None
                stats["updated"] += 1
            else:
                stats["unchanged"] += 1
            if not app.title and role:
                app.title = role
        if app is not None:
            app.last_email_at, app.last_email_kind, app.updated_at = m.received_at, kind, now
        s.add(MailEvent(message_key=m.key, application_id=app.id if app else None, kind=kind, company=company, role=role,
                        subject=m.subject[:300] or "(no subject)", sender=m.sender[:200], received_at=m.received_at))
        seen.add(m.key)
    stats["ghosted"] = mark_ghosted(s)
    return stats


def mark_ghosted(s: Session) -> int:
    """Applied, and nothing back for ghost_after_days (a confirmation email doesn't count as a reply)."""
    cutoff = utcnow() - timedelta(days=settings.ghost_after_days)
    n = 0
    for a in s.scalars(select(Application).where(Application.status == "applied", Application.applied_at < cutoff)):
        if a.last_email_at is None or a.last_email_kind == "applied" or aware(a.last_email_at) < cutoff:
            a.status, a.updated_at = "ghosted", utcnow()
            n += 1
    return n


def run_mail_sync(s: Session, days: int | None = None) -> dict:
    if not (settings.smtp_user and settings.smtp_password):
        return {"ok": False, "reason": "No Gmail address/app password (GRADIENT_SMTP_USER / GRADIENT_SMTP_PASSWORD)"}
    started = utcnow()
    try:
        mails = fetch_mail(days or settings.mail_sync_days)
    except (imaplib.IMAP4.error, OSError) as exc:
        msg = str(exc)
        if "AUTHENTICATIONFAILED" in msg.upper() or "Invalid credentials" in msg:
            msg = "Gmail refused the login: use a 16-letter App Password, and turn IMAP on in Gmail settings"
        result = {"ok": False, "reason": msg[:300]}
    else:
        result = {"ok": True, **apply_mail(s, mails)}
    result["at"] = started.isoformat()
    art = s.get(Artifact, SYNC_ARTIFACT) or Artifact(name=SYNC_ARTIFACT)
    art.version, art.created_at, art.data = "1", started, json.dumps(result).encode()
    s.merge(art)
    return result


def last_sync(s: Session) -> dict | None:
    art = s.get(Artifact, SYNC_ARTIFACT)
    return json.loads(art.data) if art and art.data else None
