"""Iris job sheets: tab and row parsing, slug guesses, and the title cross-check that keeps a
generic company name from attaching to someone else's board (no network)."""

import asyncio
import json
from pathlib import Path

from gradient.ingest.sources.sheets import (companies_to_probe, discover_sheet_boards, parse_rows, parse_tabs,
                                            probe_company, slug_candidates)

FIX = Path(__file__).parent / "fixtures"


class Resp:
    def __init__(self, status, data=None):
        self.status, self._data = status, data

    def json(self):
        return self._data


class FakeHttp:
    def __init__(self, boards: dict[str, dict]):
        self.boards, self.calls = boards, []

    async def get(self, url, **kw):
        self.calls.append(url)
        for needle, data in self.boards.items():
            if needle in url:
                return Resp(200, data)
        return Resp(404)


def test_parse_tabs_skips_start_here():
    assert parse_tabs((FIX / "sheet_htmlview.html").read_text()) == [("Data & AI", "108283242")]


def test_parse_rows_keeps_only_job_rows():
    rows = parse_rows((FIX / "sheet_tab.csv").read_text(encoding="utf-8"), "blr")
    assert rows and all(r["company"] != "Company" for r in rows)
    assert rows[0] == {"company": "Karya", "title": "Research Engineering Intern, AI Evaluations", "domain": "Data & AI",
                       "experience": "Internship", "added": "16 Nov 2026", "region": "blr"}
    assert rows[-1]["company"] == "Zyphra"


def test_slug_candidates():
    assert slug_candidates("Pear-VC")[0] == "Pear-VC"
    assert "sambanova" in slug_candidates("SambaNova")
    assert "lila-sciences" in slug_candidates("Lila Sciences")
    assert "phonepe" in slug_candidates("PHONEPELIMITED") or "phonepelimited" in slug_candidates("PHONEPELIMITED")


def test_board_accepted_only_when_titles_overlap():
    titles = {"machine learning engineer"}
    other_arena = FakeHttp({"greenhouse.io/v1/boards/arena/": {"jobs": [{"title": "Barista"}]}})
    assert asyncio.run(probe_company(other_arena, "Arena", titles)) is None
    real = FakeHttp({"ashbyhq.com/posting-api/job-board/Arena": {"jobs": [{"title": "Machine Learning Engineer"}]}})
    assert asyncio.run(probe_company(real, "Arena", titles)) == ("ashby", "Arena")


def test_discover_skips_known_and_recently_tried():
    rows = parse_rows((FIX / "sheet_tab.csv").read_text(encoding="utf-8"), "blr")
    http = FakeHttp({"api.lever.co/v0/postings/zyphra": [{"text": "Research Engineer, Pretraining"}]})
    known = {"karya", "instawork"}
    tried = {"arena": "2026-12-10T00:00:00+00:00"}
    found, tried = asyncio.run(discover_sheet_boards(http, rows, known, tried, "2026-12-16T00:00:00+00:00"))
    assert found == {("lever", "zyphra"): "Zyphra"}
    assert not any("/karya" in u.lower() or "arena" in u.lower() for u in http.calls)
    assert tried["zyphra"] == "2026-12-16T00:00:00+00:00"
    json.dumps(tried)


def test_tech_roles_in_bengaluru_rank_first():
    rows = [{"company": "A", "title": "x", "domain": "Sales & marketing", "region": "us"},
            {"company": "B", "title": "y", "domain": "Data & AI", "region": "blr"}]
    comps = companies_to_probe(rows)
    assert comps["B"]["weight"] > comps["A"]["weight"]


def test_inroad_latest_csv_and_boards():
    from gradient.ingest.sources.inroad import latest_csv, parse_boards

    html = '<a href="/data/hiring-report/2026-w50.csv">a</a><a href="/data/hiring-report/2026-w51.csv">b</a>'
    assert latest_csv(html) == "https://inroad.work/data/hiring-report/2026-w51.csv"
    boards = parse_boards((FIX / "inroad.csv").read_text(encoding="utf-8"))
    assert boards[("greenhouse", "anthropic")] == "Anthropic" and boards[("ashby", "openai")] == "OpenAI"
    assert len(boards) == 5
