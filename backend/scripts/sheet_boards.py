"""Probe every company on the public job sheets and write matching ATS boards to
data/sheet_boards.yaml (seeded with origin "sheet"). The sweep also probes a slice each run;
this script does the whole backlog at once.

    python scripts/sheet_boards.py
"""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gradient.db import init_db, session_scope  # noqa: E402
from gradient.ingest.base import Http  # noqa: E402
from gradient.ingest.registry import SHEET_BOARDS_FILE  # noqa: E402
from gradient.ingest.sources.sheets import discover_sheet_boards, norm_company, sheet_rows  # noqa: E402
from gradient.models import Board, Job  # noqa: E402


async def main() -> None:
    init_db()
    http = Http(max_concurrency=48, per_host=8)
    rows = await sheet_rows(http)
    with session_scope() as s:
        known = {norm_company(c) for (c,) in s.execute(select(Job.company).distinct())}
        boards = list(s.execute(select(Board.ats, Board.ident, Board.company)))
    known |= {norm_company(c) for _, _, c in boards if c} | {norm_company(i.split("|")[0]) for _, i, _ in boards}
    have = {(a, i) for a, i, _ in boards}
    print(f"{len(rows)} sheet rows", file=sys.stderr)
    found, _ = await discover_sheet_boards(http, rows, known, {}, datetime.now(timezone.utc).isoformat(), per_run=100000)
    data = yaml.safe_load(SHEET_BOARDS_FILE.read_text(encoding="utf-8")) if SHEET_BOARDS_FILE.exists() else {}
    data = data or {}
    added = 0
    for (ats, ident), company in sorted(found.items()):
        if (ats, ident) in have:
            continue
        entries = data.setdefault(ats, [])
        if not any(e.get("slug") == ident for e in entries):
            entries.append({"slug": ident, "company": company})
            added += 1
    SHEET_BOARDS_FILE.write_text("# ATS boards found through the public Iris job sheets (scripts/sheet_boards.py)\n"
                                 + yaml.safe_dump(data, sort_keys=True, allow_unicode=True), encoding="utf-8")
    print(f"{len(found)} boards matched, {added} new -> {SHEET_BOARDS_FILE}", file=sys.stderr)


if __name__ == "__main__":
    asyncio.run(main())
