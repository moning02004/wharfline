"""배포 방식 and 서비스 상태와 로그 through the API: what is saved, what a run and its approval keep, and who may read a log."""

import pytest

from tests.conftest import DEPLOYER, OWNER, VIEWER, log_text, wait_run
from tests.ops_kit import add_run, reachable_inventory
from tests.test_flow_compose_jobs import NO_REPO, _job


def _make(client, name: str, **extra) -> dict:
    r = client.post("/api/jobs", json=_job(name, NO_REPO, inventory=reachable_inventory("compose-up-inv"), **extra))
    assert r.status_code == 200, r.text
    return r.json()


def _get(client, job: dict) -> dict:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job["id"])


def _edit(client, job: dict, **extra):
    return client.put(f"/api/jobs/{job['id']}", json=_job(job["name"], NO_REPO, inventory="compose-up-inv", envMode="keep", **extra) | {"files": None})


def _run(client, job: dict, **extra):
    return client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "latest", "groups": [], "extraTags": {"APP_VERSION": "v1"}, **extra})


def test_a_job_deploys_as_before_unless_told(client, login):
    login(OWNER, sudo=True)
    job = _make(client, "up · usual")
    assert (job["upMode"], job["canDown"], job["usesCompose"], job["watch"]) == ("replace", True, True, None)
    run = wait_run(client, _run(client, job).json()["no"])
    assert run["status"] == "ok" and run["upMode"] == "replace" and "compose down" not in log_text(run) and "그대로 교체" in log_text(run)


def test_the_way_is_saved_and_can_differ_for_one_run(client, login):
    login(OWNER, sudo=True)
    job = _make(client, "up · down", upMode="down", watch=0)
    assert (job["upMode"], job["watch"]) == ("down", 0)
    run = wait_run(client, _run(client, job).json()["no"])
    assert run["upMode"] == "down" and "docker compose down --remove-orphans && docker compose up -d" in log_text(run)
    once = wait_run(client, _run(client, job, upMode="replace").json()["no"])
    assert once["upMode"] == "replace" and "compose down" not in log_text(once)
    assert _get(client, job)["upMode"] == "down"  # only that run

    assert _edit(client, job).status_code == 200  # an older page doesn't know these fields: they stay
    assert (_get(client, job)["upMode"], _get(client, job)["watch"]) == ("down", 0)
    assert _edit(client, job, upMode="replace", watch=45).status_code == 200
    assert (_get(client, job)["upMode"], _get(client, job)["watch"]) == ("replace", 45)


@pytest.mark.parametrize("bad", [{"upMode": "wipe"}, {"watch": -1}, {"watch": 601}])
def test_what_a_form_may_not_say(client, login, bad):
    login(OWNER, sudo=True)
    assert client.post("/api/jobs", json=_job("up · bad", NO_REPO, **bad)).status_code in (400, 422)


def test_a_job_without_compose_has_no_way_to_pick(client, login):
    login(OWNER, sudo=True)
    inv = reachable_inventory("compose-up-inv")
    r = client.post("/api/jobs", json=_job("up · plain", None, inventory=inv, files=[], image="nginx:1.27", script=[{"name": "a", "run": "docker restart web"}]))
    assert r.status_code == 200, r.text
    job = r.json()
    assert job["usesCompose"] is False and job["canDown"] is False
    assert client.post(f"/api/jobs/{job['id']}/runs", json={"tag": "1.27", "groups": [], "upMode": "down"}).status_code == 400
    assert client.get(f"/api/jobs/{job['id']}/services").status_code == 400


def test_an_approver_sees_the_way_and_it_holds(client, login):
    login(OWNER, sudo=True)
    job = _make(client, "up · guarded", protected=True, editors={"groups": [], "members": [DEPLOYER]})
    login(DEPLOYER)
    asked = _run(client, job, upMode="down").json()
    assert asked["status"] == "approval"
    login(OWNER, sudo=True)
    assert client.get(f"/api/runs/{asked['no']}").json()["upMode"] == "down"
    r = client.post(f"/api/runs/{asked['no']}/approve")
    assert r.status_code == 200, r.text
    run = wait_run(client, r.json().get("no", asked["no"]))
    assert run["upMode"] == "down" and "compose down" in log_text(run)


REPORT = {"at": 1.0, "changed": True, "servers": [{"host": "web-1", "note": "", "missing": [], "services": [
    {"id": "a", "name": "shop-be-1", "service": "be", "state": "bad", "text": "계속 재시작돼요 (종료 코드 1)", "image": "be:v2", "code": 1, "restarts": 5, "health": "", "oom": False, "error": "",
     "fresh": True, "log": "2026-12-27T01:00:00Z Error: connect ECONNREFUSED db:5432", "probe": ""},
    {"id": "b", "name": "shop-fe-1", "service": "fe", "state": "ok", "text": "정상이에요", "image": "fe:v2", "code": 0, "restarts": 0, "health": "", "oom": False, "error": "", "fresh": True, "log": "hi", "probe": ""}]}]}


def test_a_failed_run_shows_its_services_and_only_some_read_the_log(client, login):
    login(OWNER, sudo=True)
    job = _make(client, "up · failed", editors={"groups": [], "members": [VIEWER]})
    no = add_run(job, "bad", up_mode="replace", services=REPORT, steps=["준비"], log=[], failure={"kind": "change", "step": "배포 후 확인", "hosts": ["web-1"]})
    got = client.get(f"/api/runs/{no}/services").json()
    assert got["summary"].startswith("be 실패") and "ECONNREFUSED" in got["servers"][0]["services"][0]["log"]
    card = client.get(f"/api/ai/runs/{no}/explain").json()
    assert card["cause"] == "db_connect" and card["why"].startswith("be가 데이터베이스에 연결하지 못했어요") and "ECONNREFUSED" in card["line"]
    assert "be만 정상이 아니에요" in card["what"] and "services" not in client.get(f"/api/runs/{no}").json()

    login(VIEWER)
    assert "ECONNREFUSED" not in client.get(f"/api/runs/{no}/services").text
    assert "ECONNREFUSED" not in client.get(f"/api/ai/runs/{no}/explain").text
    assert client.get(f"/api/jobs/{job['id']}/services/log?host=x&container=y").status_code == 403
    assert client.get(f"/api/jobs/{job['id']}/services").status_code == 200


def test_a_run_from_before_has_no_services(client, login):
    login(OWNER, sudo=True)
    no = add_run(_make(client, "up · old"), "ok", log=[], steps=[])
    assert client.get(f"/api/runs/{no}/services").json() is None and client.get(f"/api/runs/{no}").json()["upMode"] is None
