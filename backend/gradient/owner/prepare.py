"""Turn a queued role into a ready-to-submit application packet.

A packet holds everything a form needs: the ATS and its public apply-form URL, the CV to attach
(tailored if available, else the master), a short cover letter, and an answer for every form
question the CV can answer truthfully. Questions it can't answer (salary, notice period when
unset, custom essays) are listed under `needs_you` instead of being guessed.

Nothing here submits anything. Packets move queued -> ready; the owner approves a batch
(ready -> approved), and scripts/apply_assist.py fills the approved forms in a visible browser
and leaves the final Submit, plus any CAPTCHA or login, to the owner.
"""

import re

from ..db import utcnow
from ..models import Job

# Public application-form URLs per ATS. Ids come from the job's source key and source id.
FORM_URLS = {
    "greenhouse": "https://job-boards.greenhouse.io/{slug}/jobs/{id}",
    "lever": "https://jobs.lever.co/{slug}/{id}/apply",
    "ashby": "https://jobs.ashbyhq.com/{slug}/{id}/application",
}
AUTOFILL = set(FORM_URLS)  # form layouts apply_assist.py knows how to fill

# Form-question label -> answer key. First match wins; checked against the lowercased label.
_LABELS = [
    (r"\bfirst name\b|^first$", "first_name"),
    (r"\blast name\b|surname|family name", "last_name"),
    (r"preferred name", "first_name"),
    (r"^(full )?name\b", "full_name"),
    (r"e-?mail", "email"),
    (r"phone|mobile", "phone"),
    (r"linkedin", "linkedin"),
    (r"github", "github"),
    (r"portfolio|website|personal site", "portfolio"),
    (r"current (location|city)|where are you (located|based)|^location|city", "location"),
    (r"authori[sz]ed to work|work authori[sz]ation|eligible to work|right to work", "work_authorization"),
    (r"sponsor", "needs_sponsorship"),
    (r"relocat", "willing_to_relocate"),
    (r"years of (relevant |professional )?experience|how many years", "years_experience"),
    (r"notice period|when can you start|earliest start|availability to start", "notice_period"),
    (r"current (ctc|salary|compensation)", "current_ctc"),
    (r"expected (ctc|salary|compensation)|salary expectation|desired (salary|compensation)", "expected_ctc"),
    (r"remote", "remote"),
    (r"cover letter", "cover_letter"),
    (r"why (do you want to|are you interested in) (work|join)|why this company|why .* us\b", "why_this_company"),
    (r"why (this|the) role|why are you interested in (this|the) (role|position)", "why_this_role"),
    (r"project you|proud of|relevant project", "relevant_project"),
    (r"resume|cv", "resume"),
]


def apply_target(job: Job) -> dict:
    ats, _, slug = (job.source_key or "").partition(":")
    if ats in FORM_URLS and slug and job.source_job_id:
        return {"ats": ats, "slug": slug, "job_ref": job.source_job_id,
                "form_url": FORM_URLS[ats].format(slug=slug, id=job.source_job_id), "autofill": True}
    return {"ats": ats or job.source, "slug": slug, "job_ref": job.source_job_id, "form_url": job.url, "autofill": False}


def standard_answers(cv: dict) -> dict:
    contact, facts = cv.get("contact", {}), cv.get("facts", {})
    links = {k.lower(): v for k, v in contact.get("links", [])}
    full = cv.get("name", "").strip()
    first, _, last = full.partition(" ")
    return {
        "full_name": full, "first_name": first, "last_name": last,
        "email": contact.get("email", ""), "phone": contact.get("phone", ""), "location": contact.get("location", ""),
        "linkedin": links.get("linkedin", ""), "github": links.get("github", ""), "portfolio": links.get("portfolio", ""),
        "work_authorization": facts.get("work_authorization", ""),
        "needs_sponsorship": facts.get("needs_sponsorship", "No, for roles in India"),
        "willing_to_relocate": facts.get("willing_to_relocate", ""), "remote": facts.get("remote", ""),
        "years_experience": facts.get("years_experience", ""), "notice_period": facts.get("notice_period", ""),
        "current_ctc": facts.get("current_ctc", ""), "expected_ctc": facts.get("expected_ctc", ""),
    }


def answer_key(label: str) -> str | None:
    low = (label or "").lower().strip()
    for pattern, key in _LABELS:
        if re.search(pattern, low):
            return key
    return None


def cover_letter(cv: dict, job: Job, tailored: dict | None) -> str:
    """Short and plain, assembled only from CV text (and the tailoring answers, which were
    themselves checked against the CV). No invented claims."""
    answers = (tailored or {}).get("answers", {})
    summary = ((tailored or {}).get("cv") or cv).get("summary", "")
    projects = ((tailored or {}).get("cv") or cv).get("projects", [])
    top = projects[0] if projects else None
    lines = [f"Dear {job.company} hiring team,", "",
             f"I'm applying for the {job.title} role. {summary}".strip()]
    if answers.get("why_this_role"):
        lines += ["", answers["why_this_role"]]
    if top and top.get("bullets"):
        lines += ["", answers.get("relevant_project") or f"A relevant example is {top['title']}: {top['bullets'][0]}"]
    lines += ["", "My CV is attached. Thank you for your time.", "", cv.get("name", "")]
    return "\n".join(lines).replace("—", ", ")


def build_packet(cv: dict, job: Job, tailored: dict | None, questions: list[dict] | None = None) -> dict:
    """questions: the form's own questions when the ATS publishes them (Greenhouse does):
    [{label, required, fields: [{name, type}]}]."""
    base = standard_answers(cv)
    answers = {**base, **{k: v for k, v in ((tailored or {}).get("answers") or {}).items() if v}}
    letter = cover_letter(cv, job, tailored)
    answers["cover_letter"] = letter
    fields, needs_you = [], []
    for q in questions or []:
        label = q.get("label", "")
        key = answer_key(label)
        value = "(attach CV)" if key == "resume" else answers.get(key, "") if key else ""
        fields.append({"label": label, "required": bool(q.get("required")), "key": key, "value": value,
                       "names": [f.get("name") for f in q.get("fields", [])]})
        if q.get("required") and not value:
            needs_you.append(label)
    # Without a published question list, flag the common blanks the owner should fill once in facts.
    if not questions:
        needs_you = [k.replace("_", " ") for k in ("notice_period", "expected_ctc") if not base.get(k)]
    return {"target": apply_target(job), "answers": answers, "fields": fields, "needs_you": needs_you,
            "cover_letter": letter, "cv": "tailored" if tailored else "master", "prepared_at": utcnow().isoformat()}


async def greenhouse_questions(http, slug: str, job_id: str) -> list[dict]:
    try:
        data = await http.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}?questions=true", timeout=30)
    except Exception:
        return []
    return [{"label": q.get("label", ""), "required": q.get("required", False), "fields": q.get("fields", [])}
            for q in data.get("questions", [])]
