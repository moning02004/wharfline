"""Lists read the database a few times, not again for every job or run: the dashboard and job pages stay fast."""

import pytest
from sqlalchemy import event, select

from app import models as m
from app.db import SessionLocal, engine
from tests.conftest import OWNER


@pytest.fixture
def queries():
    seen: list[str] = []

    def count(conn, cursor, statement, *_):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    yield seen
    event.remove(engine, "before_cursor_execute", count)


def test_run_lists_leave_the_logs_in_the_database(client, login, queries):
    login(OWNER)
    queries.clear()
    assert client.get("/api/runs").status_code == 200
    runs_selects = [q for q in queries if "FROM runs" in q]
    assert runs_selects and not any("runs.log" in q for q in runs_selects)

    with SessionLocal() as db:  # one run's own log still comes back
        no = db.scalar(select(m.Run.no).where(m.Run.log.is_not(None)).limit(1))
    if no:
        assert "events" in client.get(f"/api/runs/{no}").json()


def test_a_job_page_asks_for_its_own_runs(client, login):
    login(OWNER)
    every = client.get("/api/runs").json()
    job = every[0]["jobId"]
    mine = client.get("/api/runs", params={"job": job, "limit": 2}).json()
    assert [r["no"] for r in mine] == [r["no"] for r in every if r["jobId"] == job][:2]


def test_the_job_list_does_not_ask_again_for_each_job(client, login, queries):
    login(OWNER)
    queries.clear()
    jobs = client.get("/api/jobs").json()
    assert len(jobs) >= 3
    once = ("FROM inventories", "FROM images", "FROM members", "FROM job_secret_vars", "FROM repos", "FROM sessions", "FROM settings")
    for table in once:
        asked = [q for q in queries if table in q]
        assert len(asked) == len(set(asked)), f"{table} asked again: {len(asked)}×"
