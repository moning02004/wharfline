"""Next to a job, a successful build says where its deploy is (배포 대기 → 배포 중) and leaves once the job deployed it."""

import time

from tests.conftest import builtin_job, last_run_no, send_hook, wait_run
from tests.test_flow_build_repo import secret  # noqa: F401  (fixture)

REPO = "acme/stage-src"
URL = f"https://git.example/{REPO}"
IMAGE = "ghcr.io/acme/stage-app"


def _job(client, name: str, **extra) -> dict:
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job(name, inv, f"{IMAGE}:v1.0.0", buildRepos=[{"url": URL, "branch": "main"}], **extra))
    assert r.status_code == 200, r.text
    return r.json()


def _build(run_id: int, status: str, conclusion: str | None = None) -> dict:
    run = {"id": run_id, "run_number": run_id % 100, "name": "image", "display_title": "update", "head_branch": "main",
           "head_sha": f"5ea9e{run_id}", "status": status, "html_url": f"{URL}/actions/runs/{run_id % 100}"}
    if conclusion:
        run["conclusion"] = conclusion
    return {"repository": {"full_name": REPO}, "workflow_run": run}


def _pushed(tag: str) -> dict:
    return {"action": "created", "repository": {"full_name": REPO},
            "package": {"type": "container", "name": "stage-app", "version": tag, "owner": {"login": "acme"}}}


def _build_of(client, job_id: str) -> dict | None:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)["build"]


def test_a_successful_build_waits_deploys_and_leaves(client, login, secret):  # noqa: F811
    job = _job(client, "stage · auto", hook=True, protected=False, autoDelay=1)
    send_hook(client, secret, "workflow_run", _build(8201, "in_progress"))
    assert _build_of(client, job["id"])["status"] == "in_progress"
    send_hook(client, secret, "package", _pushed("v1.3.0"))

    before = last_run_no(client)
    assert send_hook(client, secret, "workflow_run", _build(8201, "completed", "success")).json()["queued"] == ["stage · auto"]
    b = _build_of(client, job["id"])
    assert b["status"] == "success" and b["deployStage"] == "waiting"  # 배포 대기, not 빌드 성공

    end = time.time() + 10
    while time.time() < end and last_run_no(client) == before:
        time.sleep(0.05)
    run = wait_run(client, last_run_no(client))
    assert run["status"] == "ok" and run["tag"] == "v1.3.0"
    assert _build_of(client, job["id"]) is None  # deployed: the job's own status says so


def test_a_build_nothing_deploys_stays_a_new_version(client, login, secret):  # noqa: F811
    job = _job(client, "stage · manual", hook=False)
    send_hook(client, secret, "workflow_run", _build(8202, "in_progress"))
    send_hook(client, secret, "package", _pushed("v1.4.0"))
    send_hook(client, secret, "workflow_run", _build(8202, "completed", "success"))
    b = _build_of(client, job["id"])
    assert b["status"] == "success" and b.get("deployStage") is None  # 빌드 성공: someone may deploy it by hand
