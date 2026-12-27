"""배포 전 확인, 배포 후 확인 and 서비스, through the API."""

import time

import pytest
from sqlalchemy import select

from app import executor, preflight, registryclient, services
from app import models as m
from app.db import SessionLocal
from tests.conftest import DEPLOYER, OWNER, VIEWER, builtin_job, last_run_no, log_text, wait_run


def _job(client, name: str, **kw) -> dict:
    r = client.post("/api/jobs", json=builtin_job(name, kw.pop("inventory", "staging"), kw.pop("image", "ghcr.io/acme/easy"), **kw))
    assert r.status_code == 200, r.text
    return r.json()


def _look(client, job: dict, **body) -> dict:
    r = client.post(f"/api/jobs/{job['id']}/preflight", json=body)
    assert r.status_code == 200, r.text
    return {**r.json(), "by": {c["key"]: c for c in r.json()["checks"]}}


def _registry(monkeypatch, why: str) -> None:
    monkeypatch.setattr(registryclient, "look", lambda *a: (None, why) if why else ("sha256:" + "0" * 64, ""))


def _deploy(client, job: dict, tag: str) -> dict:
    r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": tag})
    assert r.status_code == 200, r.text
    return wait_run(client, r.json()["no"])


def test_the_dialog_says_what_changes(client, login):
    job = _job(client, "easy-changes", envMode="paste", envVars=[["A", "1"], ["B", "2"]])
    first = _look(client, job, tag="v1.0.0")
    assert first["changes"]["versions"] == [{"name": "easy", "var": "", "from": None, "to": "v1.0.0"}]
    assert first["changes"]["env"]["state"] == "unknown" and not first["blocked"]
    assert {c["state"] for c in first["checks"] if c["key"] in ("image", "busy")} == {"pass"}
    before = last_run_no(client)
    assert _deploy(client, job, "v1.0.0")["status"] == "ok"
    assert last_run_no(client) == before + 1  # looking ahead started nothing
    assert _look(client, job, tag="v1.1.0")["changes"]["env"]["state"] == "same"

    login(OWNER, sudo=True)
    body = {**builtin_job("easy-changes", "staging", "ghcr.io/acme/easy"), "envMode": "paste", "envVars": [["A", "1"], ["B", "secret-value"], ["C", "3"]]}
    assert client.put(f"/api/jobs/{job['id']}", json=body).status_code == 200
    now = _look(client, job, tag="v1.1.0")
    assert now["changes"]["versions"][0]["from"] == "v1.0.0"
    env = now["changes"]["env"]
    assert env["state"] == "changed" and sorted(env["names"]) == ["B", "C"] and "secret-value" not in str(now)


def test_a_version_the_registry_does_not_have_stops_dialog_and_deploy_alike(client, login, monkeypatch):
    job = _job(client, "easy-missing")
    _registry(monkeypatch, "missing")
    seen = _look(client, job, tag="v9.9.9")
    assert seen["blocked"] and seen["by"]["image"]["state"] == "block" and seen["by"]["image"]["todo"]
    before = last_run_no(client)
    r = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "v9.9.9"})
    assert r.status_code == 400 and "레지스트리에 없는 버전" in r.json()["detail"] and last_run_no(client) == before
    with SessionLocal() as db:  # a version that isn't there is not remembered either
        assert not db.scalar(select(m.ImageTag).where(m.ImageTag.name == "v9.9.9"))


@pytest.mark.parametrize("why", ["unreachable", "denied"])
def test_a_registry_that_cannot_be_asked_only_warns(client, login, monkeypatch, why):
    job = _job(client, f"easy-{why}")
    _registry(monkeypatch, why)
    assert _look(client, job, tag="v1.0.0")["by"]["image"]["state"] == "warn"
    assert _deploy(client, job, "v1.0.0")["status"] == "ok"  # as before


def test_an_image_the_servers_build_themselves_only_warns(client, login, monkeypatch):
    job = m.Job(name="x", image="a/b", script=[{"name": "만들기", "run": "docker compose up -d --build"}], files=[])
    w = [preflight.Wanted("a/b", "v1", why="missing")]
    assert preflight.images(job, w)["state"] == "warn"
    job.script = [{"name": "올리기", "run": "docker compose pull && docker compose up -d"}]
    assert preflight.images(job, w)["state"] == "block"
    job.files = [{"path": "compose.yml", "content": "services:\n  a:\n    build: .\n"}]
    assert preflight.images(job, w)["state"] == "warn"


def test_approving_looks_again(client, login, monkeypatch):
    job = _job(client, "easy-approve", protected=True, editors={"groups": [], "members": [DEPLOYER]})
    login(DEPLOYER)
    assert _look(client, job, tag="v1.0.0")["changes"]["approval"]["needed"] is True
    no = client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "v1.0.0"}).json()["no"]
    login(OWNER)
    assert _look(client, job, tag="v1.0.0")["by"]["busy"]["state"] == "warn"  # one waits already
    _registry(monkeypatch, "missing")
    r = client.post(f"/api/runs/{no}/approve")
    assert r.status_code == 409 and client.get(f"/api/runs/{no}").json()["status"] == "approval"
    _registry(monkeypatch, "")
    assert client.post(f"/api/runs/{no}/approve").status_code == 200
    assert wait_run(client, no)["status"] == "ok"
    assert client.post(f"/api/runs/{no}/approve").status_code == 400


def test_only_those_who_may_run_and_see_the_job_look_ahead(client, login):
    job = _job(client, "easy-hidden")
    login(VIEWER)
    assert client.post(f"/api/jobs/{job['id']}/preflight", json={}).status_code == 403
    login(DEPLOYER)
    assert client.post(f"/api/jobs/{job['id']}/preflight", json={}).status_code == 404
    assert "easy-hidden" not in str(client.get("/api/services").json())


# ---------- servers and disks ----------

def test_a_version_that_failed_in_staging_warns_in_production(client, login):
    staging = _job(client, "easy-bad · staging", image="ghcr.io/acme/easy-bad")
    prod = _job(client, "easy-bad · production", image="ghcr.io/acme/easy-bad")
    _deploy(client, staging, "v1.0.0")
    no = _deploy(client, staging, "v1.1.0")["no"]

    def failed(kind: str | None) -> dict:
        with SessionLocal() as db:
            run = db.get(m.Run, no)
            run.status, run.failure = ("bad", {"kind": kind, "step": "x", "hosts": []}) if kind else ("ok", None)
            db.commit()
        return _look(client, prod, tag="v1.1.0")

    seen = failed("change")
    assert seen["by"]["failed"]["state"] == "warn" and "staging" in seen["by"]["failed"]["reason"] and not seen["blocked"]
    assert "failed" not in _look(client, prod, tag="v1.0.0")["by"]
    assert "failed" not in failed("before_change")["by"]  # not the version's fault
    failed("change")
    assert _deploy(client, staging, "v1.1.0")["status"] == "ok"  # it worked the next time
    assert "failed" not in _look(client, prod, tag="v1.1.0")["by"]


def _host(n: int, seen: float | None = 0.0, **info) -> m.Host:
    now = time.time()
    return m.Host(id=8800 + n, name=f"web-{n}", ip="10.0.0.1", port=22, ssh_user="deploy", grp="web", host_key="ok", status="on",
                  agent_id=None if seen is None else f"a{n}", agent_seen=None if seen is None else now - seen, agent_info=info)


# each server: (its number, seconds since it was heard from; None without an agent). Made in the test, not here: a whole
# run of the tests takes longer than a server counts as just seen.
@pytest.mark.parametrize("hosts,state,word", [
    ([], "block", "서버가 없어요"),
    ([(1, 0), (2, 0)], "pass", "2대 모두"),
    ([(1, 0), (2, 900)], "warn", "web-2"),
    ([(1, 900), (2, 900)], "block", "모두 연결돼 있지 않아요"),
    ([(1, 120), (2, 900)], "warn", "2대 중 2대"),  # may be back in a moment
    ([(1, None)], "block", "에이전트가 없어요"),
    ([(1, 0), (2, None)], "warn", "빼고"),
])
def test_servers(monkeypatch, hosts, state, word):
    monkeypatch.setattr(executor, "simulated", lambda: False)
    got = preflight.servers(m.Job(name="x", run_user=None), m.Inventory(name="i", ssh_user="deploy"), [_host(*h) for h in hosts], time.time())
    assert got["state"] == state and word in got["reason"]
    assert got["todo"] or state == "pass"


def test_disks():
    gb, now = 2**30, time.time()
    info = lambda free, at=0.0: {"caps": ["health"], "healthAt": now - at, "disk": [{"path": "/", "total": 100 * gb, "free": free}]}  # noqa: E731
    look = lambda *hs: preflight.disk([_host(n, **i) for n, i in enumerate(hs, 1)], now)  # noqa: E731
    assert look({}) is None and look(info(gb, at=3600)) is None  # an older agent, an old report: nothing is claimed
    assert look(info(50 * gb))["state"] == "pass"
    assert (look(info(50 * gb), info(9 * gb))["state"], look(info(50 * gb), info(9 * gb))["reason"][:5]) == ("warn", "web-2")
    assert look(info(50 * gb), info(gb // 10))["state"] == "block"


# ---------- 배포 후 확인 ----------

CHECK = {"kind": "http", "url": "http://127.0.0.1:8080/health", "status": 200}


def test_jobs_check_nothing_unless_asked(client, login):
    job = _job(client, "easy-verify")
    assert job["verify"] is None
    assert "배포 후 확인" not in _deploy(client, job, "v1.0.0")["steps"]

    body = builtin_job("easy-verify", "staging", "ghcr.io/acme/easy")
    del body["envMode"]
    got = client.put(f"/api/jobs/{job['id']}", json={**body, "verify": CHECK}).json()
    assert got["verify"] == {**CHECK, "timeout": 60}
    assert client.put(f"/api/jobs/{job['id']}", json=body).json()["verify"] == got["verify"]  # not sent: kept
    run = _deploy(client, job, "v1.1.0")
    assert run["status"] == "ok" and run["steps"][-1] == "배포 후 확인" and "127.0.0.1:8080/health" in log_text(run)

    client.put(f"/api/jobs/{job['id']}", json={**body, "verify": {**CHECK, "url": "http://127.0.0.1/fail"}})
    run = _deploy(client, job, "v1.2.0")
    assert run["status"] == "bad" and run["failure"]["kind"] == "change" and run["failure"]["step"] == "배포 후 확인"
    assert next(j for j in client.get("/api/jobs").json() if j["id"] == job["id"])["tagNow"] == "v1.1.0"  # what 되돌리기 goes back to
    assert client.put(f"/api/jobs/{job['id']}", json={**body, "verify": {"kind": "off"}}).json()["verify"] is None
    assert client.put(f"/api/jobs/{job['id']}", json={**body, "verify": {**CHECK, "url": "javascript:1"}}).status_code == 400


# ---------- 서비스 ----------

def _service(client, name: str) -> dict:
    return next(x for x in client.get("/api/services").json() if x["name"] == name)


def test_staging_goes_on_to_production(client, login):
    ref = "ghcr.io/acme/cart"
    stg, prod = _job(client, "cart · staging", image=ref), _job(client, "cart · production", image=ref, inventory="production", protected=True)
    got = _service(client, "cart")
    assert [e["label"] for e in got["envs"]] == ["staging", "production"] and got["promotions"][0]["ok"] is False
    _deploy(client, stg, "v1.0.0"), _deploy(client, prod, "v1.0.0")
    assert "같아요" in _service(client, "cart")["promotions"][0]["why"]
    _deploy(client, stg, "v1.1.0")
    p = _service(client, "cart")["promotions"][0]
    assert (p["ok"], p["tag"], p["from"], p["to"]) == (True, "v1.1.0", stg["id"], prod["id"])
    _deploy(client, prod, p["tag"])
    _deploy(client, prod, "v1.2.0")
    assert "더 새 버전" in _service(client, "cart")["promotions"][0]["why"]  # never a step back


def _j(name: str, image: str | None = "r/x", inventory: str = "all", **kw) -> m.Job:
    return m.Job(id=name, ord=0, name=name, image=image, inventory=inventory, extra_images=kw.pop("extra", []), tag_now=kw.pop("tag", "-"), **kw)


def test_what_belongs_together():
    names = lambda jobs: [[j.name for j in g] for g in services.group(jobs)]  # noqa: E731
    assert names([_j("shop · staging"), _j("shop · production")]) == [["shop · staging", "shop · production"]]
    assert names([_j("쇼핑몰 운영"), _j("shop-stg")]) == [["쇼핑몰 운영", "shop-stg"]]  # same image, one of each
    assert len(names([_j("api · staging"), _j("api · production"), _j("worker · staging"), _j("worker · production")])) == 2
    assert names([_j("a-stg", None), _j("a-prod", None), _j("b-prod", None)]) == [["a-stg", "a-prod"], ["b-prod"]]
    assert services.env_of(_j("shop", inventory="production"))[0] == "production"
    assert services.env_of(_j("shop", inventory="서울"))[1:] == ("서울", -1)


def test_every_shared_image_goes_along():
    x = lambda ref, var, tag: {"ref": ref, "var": var, "tagNow": tag}  # noqa: E731
    a = _j("s · staging", "r/web", tag="v2.0", extra=[x("r/api", "API", "v3.0"), x("r/only-here", "O", "v1")])
    b = _j("s · production", "r/web", tag="v1.10", extra=[x("r/api", "BACK", "v2.9"), x("r/db", "DB", "v7")])
    p = services.promotion(a, b)
    assert p["ok"] and p["tag"] == "v2.0" and p["extraTags"] == {"BACK": "v3.0"}  # DB keeps what it runs


@pytest.mark.parametrize("a,b,want", [("v1.9", "v1.10", True), ("v1.8.2", "v1.8.2", False), ("2.0.0", "v1.9", False), ("sha-1", "v1", None)])
def test_older(a, b, want):
    assert services.older(a, b) is want
