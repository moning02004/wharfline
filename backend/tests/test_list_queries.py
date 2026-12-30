"""Lists read the database a few times, not again for every job or run: the dashboard and job pages stay fast."""

import collections

import pytest
from sqlalchemy import event, select

from app import models as m
from app.routers import deploy, resources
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


def _repeats(make) -> list:
    """Statements run twice with the same values while `make(db)` builds a page, on that page's own connection only
    (runs other tests left going use connections of their own)."""
    seen: list[tuple[str, str]] = []
    with SessionLocal() as db:
        conn = db.connection()

        def count(conn, cursor, statement, params, *_):
            seen.append((statement, repr(params)))

        event.listen(conn, "before_cursor_execute", count)
        try:
            make(db)
        finally:
            event.remove(conn, "before_cursor_execute", count)
    return [(st[:60], p[:120], n) for (st, p), n in collections.Counter(seen).items() if n > 1]


PAGES = {
    "dashboard": lambda db, who: deploy.dashboard(db=db, who=who),
    "jobs": lambda db, who: deploy.job_views(db, deploy.all_jobs(db, who), None, who),
    "inventory": lambda db, who: resources.list_inventory(db=db),
}


@pytest.mark.parametrize("page", PAGES)
def test_no_page_asks_the_same_thing_twice(client, page):
    """Same statement, same values: once (jobs sharing a build repo or a build, approvals on the dashboard, servers
    per inventory)."""
    with SessionLocal() as db:
        owner = db.get(m.Member, OWNER)
        db.expunge(owner)
    assert _repeats(lambda db: PAGES[page](db, db.merge(owner, load=False))) == []


def test_menu_counts_match_the_lists(client, login):
    login(OWNER)
    counts = client.get("/api/nav/counts").json()
    assert counts["jobs"] == len(client.get("/api/jobs").json())
    assert counts["inventory"] == sum(len(i["hosts"]) for i in client.get("/api/inventory").json())
    assert counts["keys"] == len(client.get("/api/keys").json())


def test_a_renamed_job_keeps_its_previous_version_and_latest_run(client, login):
    """Runs remember the job's name when they ran; the list finds them by the job's id, so a rename loses nothing."""
    login(OWNER)
    with SessionLocal() as db:
        job = db.scalar(select(m.Job).where(m.Job.image.is_not(None), m.Job.tag_now.is_not(None)).order_by(m.Job.id).limit(1))
        before = next(j for j in client.get("/api/jobs").json() if j["id"] == job.id)
        no = db.scalar(select(m.Run.no).order_by(m.Run.no.desc()).limit(1)) + 1
        db.add(m.Run(no=no, job="이전 이름", job_id=job.id, target="-", tag="v0.0.1-old", status="ok", by="정훈", trigger="수동 실행",
                     time="어제", duration="1s", steps=[]))
        db.commit()
        jid = job.id
    try:
        after = next(j for j in client.get("/api/jobs").json() if j["id"] == jid)
        assert after["prevTag"] == "v0.0.1-old" and after["last"]["no"] == no, before["prevTag"]
    finally:
        with SessionLocal() as db:
            db.execute(m.Run.__table__.delete().where(m.Run.no == no))
            db.commit()
