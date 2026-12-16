"""Public job-list Google Sheets as a *discovery* source.

Iris (irisjobs.live) publishes two public sheets, refreshed daily: Bengaluru jobs by domain
(~3k roles, ~400 companies) and USA jobs by city (~79k roles). Every "Apply" link points at an
Iris page, not at the employer, and Iris keeps the original URL behind /api/, which its
robots.txt disallows. So the sheets are never used as job rows. They are used as a list of
companies that are hiring right now:

  1. read every tab as CSV (Google's public gviz export; the sheets are shared "anyone with link"),
  2. for each company not already on a board, guess ATS slugs from its name,
  3. accept a board only if one of its live job titles matches a title the sheet lists for that
     company, so a generic name like "Arena" can't attach to another company's board.

Accepted boards join the registry with origin "sheet" and are then fetched straight from the
ATS like any other board, with real apply links and dates.
"""

import asyncio
import csv
import io
import json
import re
from collections import defaultdict
from datetime import timedelta

from ..base import Http

SHEETS = {
    "blr": "182mCYN2zibLJToZ3fDRYc-Ki0dFesZ0jD0EBHlsFzpk",  # Bengaluru jobs by domain
    "us": "1TZVj-_XbhVBPRf-K3PF8TkK-GLYFJt-cETfVZXqqFac",  # 150,000+ USA jobs, by city
}
SKIP_TABS = {"Start here"}
GVIZ = "https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&gid={gid}"
_TAB = re.compile(r'\{name: "((?:[^"\\]|\\.)*)".{0,300}?gid: "(\d+)"', re.S)
TECH_DOMAINS = {"Data & AI", "Software", "Software engineering", "Cloud & DevOps", "Cloud, DevOps & security",
                "Internships & freshers", "Hardware", "Hardware & core engineering"}

# JSON listing APIs only: they are cheap, and they return titles to cross-check.
PROBES = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{s}/jobs", lambda j: [x["title"] for x in j.get("jobs", [])]),
    "lever": ("https://api.lever.co/v0/postings/{s}?mode=json", lambda j: [x["text"] for x in j] if isinstance(j, list) else []),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{s}", lambda j: [x["title"] for x in j.get("jobs", [])]),
    "smartrecruiters": ("https://api.smartrecruiters.com/v1/companies/{s}/postings?limit=100",
                        lambda j: [x["name"] for x in j.get("content", [])]),
    "workable": ("https://apply.workable.com/api/v1/widget/accounts/{s}", lambda j: [x["title"] for x in j.get("jobs", [])]),
    "recruitee": ("https://{s}.recruitee.com/api/offers/", lambda j: [x["title"] for x in j.get("offers", [])]),
}
_CASE_KEPT = {"ashby", "smartrecruiters"}  # slugs are case-sensitive here
_SUFFIX = re.compile(r"\b(limited|ltd|inc|llc|corp|corporation|pvt|private|usa|us|india|technologies|labs?)\b\.?", re.I)
RETRY_AFTER = timedelta(days=21)  # a company with no matching board is probed again after this


def norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def norm_company(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def parse_tabs(html: str) -> list[tuple[str, str]]:
    tabs = []
    for name, gid in _TAB.findall(html):
        name = name.encode().decode("unicode_escape")
        if name not in SKIP_TABS and (name, gid) not in tabs:
            tabs.append((name, gid))
    return tabs


def parse_rows(text: str, region: str) -> list[dict]:
    """Job rows only: banner, header and section rows lack the 'Apply' cell."""
    out = []
    for r in csv.reader(io.StringIO(text)):
        if len(r) >= 6 and r[0] and r[1] and r[4].startswith("Apply") and r[0] != "Company":
            out.append({"company": r[0].strip(), "title": r[1].strip(), "domain": r[2].strip(),
                        "experience": r[3].strip(), "added": r[5].strip(), "region": region})
    return out


async def sheet_rows(http: Http) -> list[dict]:
    rows: list[dict] = []
    for region, sid in SHEETS.items():
        html = await http.get_text(f"https://docs.google.com/spreadsheets/d/{sid}/htmlview", timeout=60)
        tabs = parse_tabs(html)
        texts = await asyncio.gather(*(http.get_text(GVIZ.format(sid=sid, gid=gid), timeout=90) for _, gid in tabs),
                                     return_exceptions=True)
        for text in texts:
            if isinstance(text, str):
                rows += parse_rows(text, region)
    return rows


def companies_to_probe(rows: list[dict]) -> dict[str, dict]:
    """company -> {titles, weight}; weight favours tech roles in Bengaluru, then tech roles anywhere."""
    out: dict[str, dict] = defaultdict(lambda: {"titles": set(), "weight": 0})
    for r in rows:
        c = out[r["company"]]
        c["titles"].add(norm_title(r["title"]))
        if r["domain"] in TECH_DOMAINS:
            c["weight"] += 3 if r["region"] == "blr" else 1
    return dict(out)


def slug_candidates(name: str) -> list[str]:
    name = name.strip()
    base = re.sub(r"\s+", " ", _SUFFIX.sub(" ", name)).strip() or name
    cands = [name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else None,
             re.sub(r"[^a-z0-9]", "", name.lower()),
             re.sub(r"[^a-z0-9]", "", base.lower()),
             re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")]
    return [c for c in dict.fromkeys(cands) if c and len(c) >= 3]


async def probe_company(http: Http, name: str, titles: set[str]) -> tuple[str, str] | None:
    """The first board whose live titles overlap the sheet's titles for this company."""
    for slug in slug_candidates(name):
        for ats, (url, extract) in PROBES.items():
            s = slug if ats in _CASE_KEPT else slug.lower()
            try:
                resp = await http.get(url.format(s=s), attempts=1, timeout=20)
                if resp.status != 200:
                    continue
                live = {norm_title(t) for t in extract(resp.json())}
            except Exception:
                continue
            if live & titles:
                return ats, s
    return None


async def discover_sheet_boards(http: Http, rows: list[dict], known_companies: set[str], tried: dict[str, str],
                                now_iso: str, per_run: int = 250) -> tuple[dict[tuple[str, str], str], dict[str, str]]:
    """Probe up to per_run untried companies. Returns ({(ats, ident): company}, updated tried map)."""
    from datetime import datetime

    now = datetime.fromisoformat(now_iso)
    comps = companies_to_probe(rows)
    todo = []
    for name, info in comps.items():
        key = norm_company(name)
        if not key or key in known_companies or info["weight"] < 3:
            continue  # weight < 3: no Bengaluru tech role and fewer than three tech roles elsewhere
        last = tried.get(key)
        if last and now - datetime.fromisoformat(last) < RETRY_AFTER:
            continue
        todo.append((info["weight"], name, info["titles"]))
    todo.sort(key=lambda x: -x[0])
    todo = todo[:per_run]
    results = await asyncio.gather(*(probe_company(http, n, t) for _, n, t in todo))
    found = {}
    for (_, name, _), hit in zip(todo, results):
        tried[norm_company(name)] = now_iso
        if hit:
            found[hit] = name
    return found, tried


def load_tried(blob: bytes | None) -> dict[str, str]:
    try:
        return json.loads(blob) if blob else {}
    except ValueError:
        return {}
