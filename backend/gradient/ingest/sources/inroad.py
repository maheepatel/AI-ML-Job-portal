"""Inroad's weekly tech hiring report (inroad.work/data/hiring-report/) as a board list.

Each week Inroad publishes a CSV of the ~300 Greenhouse, Lever and Ashby boards it reads, with
the ATS and board slug spelled out. Gradient reads those boards directly, so the CSV only adds
boards to the registry (origin "inroad"); no job rows come from Inroad. robots.txt allows /data/.
"""

import csv
import io
import re

from ..base import Http

INDEX = "https://inroad.work/data/hiring-report/"
_CSV = re.compile(r'href="(/data/hiring-report/(\d{4})-w(\d+)\.csv)"')
ATS = {"greenhouse", "lever", "ashby", "workable", "smartrecruiters", "recruitee"}


def latest_csv(index_html: str) -> str | None:
    links = sorted({(int(y), int(w), path) for path, y, w in _CSV.findall(index_html)})
    return f"https://inroad.work{links[-1][2]}" if links else None


def parse_boards(text: str) -> dict[tuple[str, str], str]:
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        ats, board = (r.get("ats") or "").strip().lower(), (r.get("board") or "").strip()
        if ats in ATS and board:
            out[(ats, board)] = (r.get("company") or "").strip() or board
    return out


async def inroad_boards(http: Http) -> dict[tuple[str, str], str]:
    url = latest_csv(await http.get_text(INDEX, timeout=30))
    return parse_boards(await http.get_text(url, timeout=60)) if url else {}
