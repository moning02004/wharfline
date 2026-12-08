"""At most WHARFLINE_RUN_CAPACITY runs play at once, across jobs; runs of one job always go one after another."""

from app import models as m
from app import runner
from app.db import SessionLocal
from tests.conftest import builtin_job, wait_run

STEPS = [{"name": "교체", "run": "echo deploy"}]


def _job(client, name, **extra):
    existing = next((j for j in client.get("/api/jobs").json() if j["name"] == name), None)
    if existing:
        return existing
    body = builtin_job(name, "staging", "", **extra) | {"playbook": {"source": "script"}, "script": STEPS}
    r = client.post("/api/jobs", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _start(client, job):
    r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "-", "groups": []})
    assert r.status_code == 200, r.text
    return r.json()


def test_runs_past_the_capacity_wait_for_a_free_slot_in_order(client, login, monkeypatch):
    monkeypatch.setattr(runner, "PACE", 0.3)
    monkeypatch.setattr(runner, "QUEUE_TICK", 0.05)
    monkeypatch.setenv("WHARFLINE_RUN_CAPACITY", str(runner.playing() + 1))  # one free slot, whatever other tests left playing
    a, b, c = (_job(client, f"capacity · {n}") for n in ("a", "b", "c"))

    first = _start(client, a)
    second = _start(client, b)
    third = _start(client, c)
    assert first["status"] == "run"
    assert second["status"] == "queued" and second["after"] == 0  # another job, but no slot
    assert third["status"] == "queued" and third["after"] == 0

    detail = client.get(f"/api/runs/{second['no']}").json()
    assert detail["status"] == "queued" and detail["queue"]["after"] is None and detail["queue"]["capacity"] >= 1

    runs = [wait_run(client, x["no"], timeout=20) for x in (first, second, third)]
    assert [r["status"] for r in runs] == ["ok", "ok", "ok"]
    with SessionLocal() as db:
        spans = [(db.get(m.Run, x["no"]).started_at, x["no"]) for x in (first, second, third)]
    assert [no for _, no in sorted(spans)] == [first["no"], second["no"], third["no"]]  # in the order asked


def test_runs_of_different_jobs_play_together_under_the_capacity(client, login, monkeypatch):
    monkeypatch.setattr(runner, "PACE", 0.3)
    monkeypatch.setenv("WHARFLINE_RUN_CAPACITY", str(runner.playing() + 5))
    a, b = _job(client, "capacity · a"), _job(client, "capacity · b")
    first, second = _start(client, a), _start(client, b)
    assert first["status"] == second["status"] == "run"
    wait_run(client, first["no"], timeout=20)
    wait_run(client, second["no"], timeout=20)


def test_a_job_waits_for_its_own_run_even_with_the_old_lock_off(client, login, monkeypatch):
    """동시 실행 잠금 is gone: a job never deploys two runs at once."""
    monkeypatch.setattr(runner, "PACE", 0.3)
    monkeypatch.setattr(runner, "QUEUE_TICK", 0.05)
    monkeypatch.setenv("WHARFLINE_RUN_CAPACITY", str(runner.playing() + 5))
    job = _job(client, "capacity · unlocked", lock=False)
    first, second = _start(client, job), _start(client, job)
    assert first["status"] == "run"
    assert second["status"] == "queued" and second["after"] == first["no"]
    assert client.get(f"/api/runs/{second['no']}").json()["queue"]["after"] == first["no"]
    assert wait_run(client, first["no"], timeout=20)["status"] == "ok"
    assert wait_run(client, second["no"], timeout=20)["status"] == "ok"


def test_capacity_setting(monkeypatch):
    monkeypatch.delenv("WHARFLINE_RUN_CAPACITY", raising=False)
    assert runner.run_capacity() == 10
    monkeypatch.setenv("WHARFLINE_RUN_CAPACITY", "3")
    assert runner.run_capacity() == 3
    monkeypatch.setenv("WHARFLINE_RUN_CAPACITY", "0")
    assert runner.run_capacity() == 1
    monkeypatch.setenv("WHARFLINE_RUN_CAPACITY", "many")
    assert runner.run_capacity() == 10
