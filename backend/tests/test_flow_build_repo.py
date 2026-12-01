"""Jobs that follow a build repo (no image link needed), their web links, and GET /api/hooks/status."""

import time

import pytest

from app import envhook
from tests.conftest import DEPLOYER, OWNER, builtin_job, last_run_no, send_hook, set_session_cookie, wait_run

REPO = "acme/follow-src"
IMAGE = "ghcr.io/acme/follow-app"
GOOD = "Basic reader"


@pytest.fixture
def secret(client):
    from app import githooks
    from app.db import SessionLocal

    with SessionLocal() as db:
        value = githooks.new_secret(db)
        db.commit()
    return value


@pytest.fixture
def gitea(monkeypatch):
    """A fake Gitea where `reader` may read (not push to) acme/follow-src."""

    def fake_get(base, path, auth):
        if auth != GOOD:
            return 401, None
        if path == "user":
            return 200, {"login": "hong"}
        if path == f"repos/{REPO}":
            return 200, {"permissions": {"admin": False, "push": False, "pull": True}}
        return 404, None

    monkeypatch.setenv("WHARFLINE_GITEA_URL", "http://gitea:3000")
    monkeypatch.setattr(envhook, "gitea_get", fake_get)


def _job(client, name: str, **extra) -> dict:
    existing = next((j for j in client.get("/api/jobs").json() if j["name"] == name), None)
    if existing:
        return existing
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job(name, inv, f"{IMAGE}:v1.0.0", **extra))
    assert r.status_code == 200, r.text
    return r.json()


def _run(run_id: int, status: str, conclusion: str | None = None, branch: str = "main", sha: str = "c0ffee1234") -> dict:
    run = {"id": run_id, "run_number": run_id % 100, "name": "image", "display_title": "update", "head_branch": branch, "head_sha": sha,
           "status": status, "html_url": f"https://git.example/{REPO}/actions/runs/{run_id % 100}"}
    if conclusion:
        run["conclusion"] = conclusion
    return {"repository": {"full_name": REPO}, "workflow_run": run}


def _view(client, job_id: str) -> dict:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)


def _build_run(client, job_name: str, after: int, timeout: float = 10) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        runs = [r for r in client.get("/api/runs").json() if r["job"] == job_name and r["no"] > after and r["trigger"].startswith("빌드 성공")]
        if runs:
            return min(runs, key=lambda r: r["no"])
        time.sleep(0.05)
    raise AssertionError(f"no build-triggered run for {job_name}")


def test_job_saves_build_repo_and_links(client, login):
    job = _job(client, "follow · save", buildRepo="https://git.example/Acme/Follow-Src/src/branch/main", buildBranch="main",
               links=[{"name": "", "url": "test.domain.com"}, {"name": "관리자", "url": "https://test.domain.com/admin"}])
    assert (job["buildRepo"], job["buildBranch"]) == (REPO, "main")  # a pasted web address is cut to owner/name
    assert job["links"] == [{"name": "test.domain.com", "url": "https://test.domain.com"},
                            {"name": "관리자", "url": "https://test.domain.com/admin"}]

    inv = client.get("/api/inventory").json()[0]["name"]
    bad = client.post("/api/jobs", json=builtin_job("follow · bad", inv, IMAGE, links=[{"name": "x", "url": "javascript:alert(1)"}]))
    assert bad.status_code == 400
    assert client.post("/api/jobs", json=builtin_job("follow · bad", inv, IMAGE, buildRepo="no-slash")).status_code == 400
    from app.routers.deploy import check_build_repo

    for addr in ("git@git.example:acme/follow-src.git", "https://github.com/acme/follow-src/tree/main", "acme/follow-src.git"):
        assert check_build_repo(addr, "") == (REPO, None)


def test_deployer_cannot_change_the_build_repo(client, login):
    job = _job(client, "follow · locked", buildRepo=REPO, editors={"groups": [], "members": [DEPLOYER]})
    login(DEPLOYER)
    body = builtin_job(job["name"], job["inventory"], f"{IMAGE}:v1.0.0", buildRepo="acme/other", links=[{"name": "", "url": "https://x.example"}],
                       editors={"groups": [], "members": [DEPLOYER]}, envMode="keep")
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["buildRepo"] == REPO and r.json()["links"] == [{"name": "x.example", "url": "https://x.example"}]
    login(OWNER)


def test_build_of_the_repo_shows_and_deploys_without_an_image_link(client, login, secret):
    job = _job(client, "follow · deploy", hook=True, protected=False, buildRepo=REPO, buildBranch="main",
               links=[{"name": "", "url": "https://test.domain.com"}])
    assert send_hook(client, secret, "workflow_run", _run(7101, "in_progress")).status_code == 200
    b = _view(client, job["id"])["build"]
    assert b and b["active"] and b["repo"] == REPO  # 빌드 중, though no image is linked to the repo

    images = client.get(f"/api/jobs/{job['id']}/images").json()
    assert images[0]["repo"] and images[0]["ref"] == REPO and images[0]["builds"][0]["runId"] == 7101

    # Another branch: neither shown nor deployed.
    send_hook(client, secret, "workflow_run", _run(7102, "in_progress", branch="feature"))
    send_hook(client, secret, "workflow_run", _run(7102, "completed", "success", branch="feature"))
    assert _view(client, job["id"])["build"]["runId"] == 7101

    # The image is pushed while the build runs; the event names the repo, so the build learns its tag.
    pkg = {"action": "created", "repository": {"full_name": REPO},
           "package": {"type": "container", "name": "follow-app", "version": "v1.2.0", "owner": {"login": "acme"}}}
    assert send_hook(client, secret, "package", pkg).json()["queued"] == []  # the tag alone doesn't deploy a job that follows a repo

    before = last_run_no(client)
    r = send_hook(client, secret, "workflow_run", _run(7101, "completed", "success")).json()
    assert r["queued"] == ["follow · deploy"]
    run = wait_run(client, _build_run(client, "follow · deploy", before)["no"])
    assert run["status"] == "ok" and run["tag"] == "v1.2.0" and run["trigger"] == "빌드 성공 #1" and run["buildId"] == r["build"]

    # The same "completed" delivered again deploys nothing more.
    assert send_hook(client, secret, "workflow_run", _run(7101, "completed", "success")).json().get("queued") is None


def test_a_build_with_no_tag_redeploys_the_default_tag(client, login, secret):
    job = _job(client, "follow · latest", hook=True, protected=False, buildRepo=REPO, buildBranch="release")
    before = last_run_no(client)
    send_hook(client, secret, "workflow_run", _run(7201, "in_progress", branch="release"))
    send_hook(client, secret, "workflow_run", _run(7201, "completed", "success", branch="release"))
    run = wait_run(client, _build_run(client, job["name"], before)["no"])
    assert run["status"] == "ok" and run["tag"] == "v1.0.0"


def test_status_follows_a_commit_from_build_to_deploy(client, login, secret, gitea):
    _job(client, "follow · status", hook=True, protected=False, buildRepo=REPO, buildBranch="hotfix",
         links=[{"name": "테스트", "url": "https://status.domain.com"}])
    set_session_cookie(client, None)  # called from a terminal: no Wharfline session, the Gitea login instead
    ask = lambda **q: client.get("/api/hooks/status", params={"repo": REPO, **q}, headers={"Authorization": GOOD})  # noqa: E731

    assert client.get("/api/hooks/status", params={"repo": REPO}).status_code == 401
    assert client.get("/api/hooks/status", params={"repo": REPO}, headers={"Authorization": "Basic nope"}).status_code == 401
    assert client.get("/api/hooks/status", params={"repo": "acme/secret"}, headers={"Authorization": GOOD}).status_code == 404
    assert ask(sha="not-a-sha").status_code == 400

    r = ask(sha="5eed5eed99")
    assert r.status_code == 200 and r.json()["state"] == "no_build" and not r.json()["done"]

    send_hook(client, secret, "workflow_run", _run(7301, "in_progress", branch="hotfix", sha="5eed5eed99aa"))
    s = ask(sha="5eed5eed").json()
    assert s["state"] == "building" and s["build"]["number"] == 1 and not s["done"]

    send_hook(client, secret, "workflow_run", _run(7301, "completed", "success", branch="hotfix", sha="5eed5eed99aa"))
    s = ask(sha="5eed5eed", wait=10).json()
    while s["state"] in ("waiting_deploy", "deploying"):
        s = ask(sha="5eed5eed", wait=10).json()
    assert s["state"] == "deployed" and s["done"] and s["ok"]
    assert s["deploys"][0]["job"] == "follow · status" and s["deploys"][0]["status"] == "ok"
    assert s["links"] == [{"name": "테스트", "url": "https://status.domain.com", "job": "follow · status"}]
    assert "https://status.domain.com" in s["message"]

    send_hook(client, secret, "workflow_run", _run(7302, "completed", "failure", branch="hotfix", sha="badbadbad1"))
    s = ask(branch="hotfix").json()
    assert s["state"] == "build_failed" and s["done"] and not s["ok"]
    login(OWNER)
