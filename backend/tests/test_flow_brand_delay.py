"""관리 → 보안 → 서비스 이름, and each job's 빌드 완료 대기 시간 (how long an auto-deploy waits)."""

import time

from app import runner
from tests.conftest import DEPLOYER, builtin_job, send_hook, wait_auto_run

STEPS = [{"name": "교체", "run": "echo deploy"}]


def test_service_name_is_wharfline_until_the_owner_changes_it(client, login):
    assert client.get("/api/auth/me").json()["serviceName"] == "wharfline"

    r = client.put("/api/security/brand", json={"serviceName": "  SAMSUNG \n 배포  "})
    assert r.status_code == 200, r.text
    assert r.json()["serviceName"] == "SAMSUNG 배포"  # one line, single spaces
    assert client.get("/api/auth/me").json()["serviceName"] == "SAMSUNG 배포"
    acts = client.get("/api/activity").json()["items"]
    assert any("서비스 이름 변경" in str(a) and "SAMSUNG 배포" in str(a) for a in acts)

    assert client.put("/api/security/brand", json={"serviceName": "가" * 31}).status_code == 400

    login(DEPLOYER)
    assert client.put("/api/security/brand", json={"serviceName": "삼성"}).status_code == 403
    login("jeonghoon@acme.kr")

    assert client.put("/api/security/brand", json={"serviceName": ""}).json()["serviceName"] == "wharfline"  # back to the default
    client.cookies.clear()
    assert client.get("/api/auth/me").json()["serviceName"] == "wharfline"  # the login screen sees it too


def _body(name, **extra):
    return builtin_job(name, "staging", "", hook=True, **extra) | {"playbook": {"source": "script"}, "script": STEPS}


def _job(client, name, **extra):
    r = client.post("/api/jobs", json=_body(name, **extra))
    assert r.status_code == 200, r.text
    return r.json()


def test_a_job_keeps_its_wait_and_empty_means_the_default(client, login):
    assert client.get("/api/auth/me").json()["autoDelayDefault"] == runner.AUTO_DELAY
    job = _job(client, f"delay · {time.time_ns()}", autoDelay=10)
    assert job["autoDelay"] == 10 and runner.auto_delay_of(job["id"]) == 10

    assert client.post("/api/jobs", json=builtin_job("delay · bad", "staging", "", autoDelay=601)).status_code == 400
    assert client.post("/api/jobs", json=builtin_job("delay · bad", "staging", "", autoDelay=-1)).status_code == 400

    body = _body(job["name"], autoDelay=None) | {"envMode": "keep"}
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["autoDelay"] is None and runner.auto_delay_of(job["id"]) == runner.AUTO_DELAY


def test_deployers_cannot_change_the_wait(client, login):
    editors = {"groups": [], "members": [DEPLOYER]}
    job = _job(client, f"delay · deployer {time.time_ns()}", autoDelay=7, editors=editors)
    login(DEPLOYER)
    body = _body(job["name"], autoDelay=0, editors=editors) | {"envMode": "keep"}
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["autoDelay"] == 7


def test_an_auto_deploy_waits_the_jobs_time(client, login):
    from app import githooks
    from app.db import SessionLocal

    with SessionLocal() as db:
        secret = githooks.new_secret(db)
        db.commit()
    inv = client.get("/api/inventory").json()[0]["name"]
    body = builtin_job(f"delay · push {time.time_ns()}", inv, "ghcr.io/acme/delay-app:v1.0.0", hook=True, autoDelay=1)
    r = client.post("/api/jobs", json=body)
    assert r.status_code == 200, r.text
    job = r.json()
    pkg = {"action": "created", "package": {"type": "container", "name": "delay-app", "version": "v1.0.1", "owner": {"login": "acme"}}}
    sent = time.time()
    send_hook(client, secret, "package", pkg)
    run = wait_auto_run(client, job["name"], timeout=15)
    from app import models as m

    with SessionLocal() as db:
        started = db.get(m.Run, run["no"]).started_at
    assert started - sent >= 0.9  # the job's 1 s, not the tests' 0 s default
