"""Neon's free plan suspends the database after 5 GB of transfer a month: keep sweeps light, and
keep the site up (with a readable reason) when the database does refuse connections."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError

from gradient.db import engine, explain_db_error, init_db, session_scope, utcnow
from gradient.ingest.base import FetchResult, RawJob
from gradient.ingest.pipeline import _process_source
from gradient.models import Job, ScrapeRun, SourceRun
from gradient.search_index import TEXT_CHARS, load_rows
from test_lifecycle import DESC, FakeAts, raw

QUOTA = OperationalError("connect", {}, Exception(
    'connection to server at "ep-cool-1.us-east-1.aws.neon.tech" (10.1.2.3), port 5432 failed: '
    "ERROR: Your project has exceeded the data transfer quota."))


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with session_scope() as s:
        for model in (SourceRun, Job, ScrapeRun):
            s.execute(delete(model))
    yield


def _sweep(jobs: list[RawJob]) -> tuple[dict, set[str], list[str]]:
    src, touched, sql = FakeAts("acme"), set(), []

    def spy(_c, _cur, statement, *_a):
        sql.append(statement)

    event.listen(engine, "before_cursor_execute", spy)
    try:
        with session_scope() as s:
            run = ScrapeRun(started_at=utcnow(), trigger="test", status="running")
            s.add(run)
            s.flush()
            res = FetchResult(jobs=jobs, seen_ids={j.source_job_id for j in jobs})
            out = _process_source(s, run, src, res, None, 1, touched, {})
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    return out, touched, [q for q in sql if q.startswith("SELECT") and "FROM jobs" in q]


def test_resweeping_never_downloads_descriptions():
    _sweep([raw("1")])
    changed = raw("1", title="NLP Engineer")
    skipped = RawJob(source_job_id="1", title="NLP Engineer", company="Acme AI", url="https://x", detail_skipped=True)
    for jobs in ([raw("1")], [changed], [skipped]):
        out, _, reads = _sweep(jobs)
        assert out["kept"] == 1 and reads
        assert not any("jobs.description" in q for q in reads)
    with session_scope() as s:
        assert s.scalars(select(Job)).one().description.startswith(DESC[:40])  # still stored


def test_unchanged_jobs_are_not_rescored():
    assert _sweep([raw("1")])[1]
    assert not _sweep([RawJob(source_job_id="1", title="x", company="Acme AI", url="https://x", detail_skipped=True)])[1]


def test_index_text_is_cut_in_the_database():
    long = raw("1")
    long.description = DESC * 40
    _sweep([long])
    with session_scope() as s:
        assert len(load_rows(s)[0]["text"]) == TEXT_CHARS


def test_quota_error_is_explained_without_the_address():
    msg = explain_db_error(QUOTA)
    assert "monthly allowance" in msg and "neon.tech" not in msg and "10.1.2.3" not in msg


def test_site_starts_and_answers_when_the_database_refuses(monkeypatch):
    from gradient.api import app as web

    def refuse(*_a, **_k):
        raise QUOTA

    monkeypatch.setattr(web, "init_db", refuse)
    monkeypatch.setattr(web, "SessionLocal", refuse)
    web._cache.clear() if hasattr(web, "_cache") else None
    with TestClient(web.app) as c:
        assert c.get("/api/health").status_code == 200
        r = c.get("/api/runs")
        assert r.status_code == 503 and "temporarily unavailable" in r.json()["detail"] and "neon" not in r.text
        h = c.get("/api/health/db").json()
        assert h["ok"] is False and "monthly allowance" in h["reason"] and "neon.tech" not in h["reason"]
