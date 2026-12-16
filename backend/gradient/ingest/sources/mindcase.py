"""Mindcase's free "every live AI job in India" library (mindcase.co/library/ai-jobs-india).

Mindcase snapshots LinkedIn's AI/ML postings in India every day (~8.6k live, ~400 new a day)
and publishes the whole table as one static JSON file, the same file its library page loads.
robots.txt allows it and the site's Content-Signal says ai-input=yes. One request per run.

Row layout (positional, to keep the file small):
  [linkedin_job_id, title, company, city, mode, posted, role_idx, applicants, last_seen, company_type_idx, seniority]
  mode: "o" on-site, "h" hybrid, "r" remote, "" unknown. applicants: LinkedIn's count, 25 = "under 25", 200 = "200+".

Rows carry no description, so each job is described from its listing facts; the classifier
works from the title, and the apply link is the LinkedIn posting itself.
"""

from datetime import datetime, timezone

from ...domain.classify import title_candidate
from ..base import FetchResult, Http, RawJob, Source, SourceError

URL = "https://mindcase.co/library/ai-jobs-india/jobs.json"
MODES = {"o": "On-site", "h": "Hybrid", "r": "Remote"}
TOO_SENIOR = {"Director", "Executive"}


class Mindcase(Source):
    name = "mindcase"
    kind = "linkedin"  # the postings are LinkedIn listings; trust scores them as such
    priority = 70
    authoritative = False  # a LinkedIn mirror: absence from one daily snapshot is not proof of closure

    def __init__(self):
        super().__init__("ai-jobs-india", "Mindcase")

    async def fetch(self, http: Http) -> FetchResult:
        data = await http.get_json(URL, timeout=90)
        rows = data.get("jobs")
        if not isinstance(rows, list) or not rows:
            raise SourceError("Mindcase jobs.json has no jobs")
        roles = data.get("roles") or []
        types = data.get("companyTypes") or []
        out = FetchResult()
        for r in rows:
            if not isinstance(r, list) or len(r) < 11:
                continue
            jid, title, company, city, mode, posted, role_i, applicants, _, type_i, seniority = r[:11]
            jid = str(jid)
            out.seen_ids.add(jid)
            if not title or not company or seniority in TOO_SENIOR or not title_candidate(title):
                continue
            remote = mode == "r" or city == "Remote"
            location = "Remote, India" if remote else f"{city}, India" if city and city != "Other" else "India"
            url = f"https://www.linkedin.com/jobs/view/{jid}"
            if skipped := self.known(jid, title, url, company):
                out.jobs.append(skipped)
                continue
            facts = [f"Role area: {roles[role_i]}" if isinstance(role_i, int) and role_i < len(roles) else "",
                     f"Seniority (LinkedIn): {seniority}" if seniority else "",
                     f"Work mode: {MODES[mode]}" if mode in MODES else "",
                     f"Company type: {types[type_i]}" if isinstance(type_i, int) and type_i < len(types) else "",
                     ("Applicants: under 25" if applicants == 25 else "Applicants: 200+" if applicants == 200
                      else f"Applicants: {applicants}") if isinstance(applicants, int) else ""]
            out.jobs.append(RawJob(
                source_job_id=jid, title=title.strip(), company=company.strip(), url=url, location=location,
                remote=remote, posted_at=_date(posted),
                description="\n".join(f for f in facts if f) + "\nListed on LinkedIn; collected by Mindcase's AI jobs in India library.",
            ))
        return out


def _date(value) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=timezone.utc)
    except ValueError:
        return None
