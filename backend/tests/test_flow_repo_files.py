"""Jobs whose files come from a Git repo: each deploy takes them from there, and with 변경 감지 asks first."""

import pytest

from app import executor, repofiles
from tests.conftest import OWNER, last_run_no, send_hook, wait_run
from tests.test_flow_build_repo import secret  # noqa: F401

URL = "https://git.example/acme/shop.git"
COMPOSE = "services:\n  web:\n    image: git.example/acme/shop:v1.0.0\n    volumes: [./nginx.conf:/etc/nginx/nginx.conf:ro]\n  db:\n    image: postgres:16\n"


class FakeRepo:
    """The repo the job reads, by ref. Tests change its files between deploys."""

    def __init__(self):
        self.refs: dict[str, dict[str, str]] = {"main": {"deploy/docker-compose.yml": COMPOSE, "deploy/nginx.conf": "server {}\n",
                                                         "deploy/.env.example": "DB_PASSWORD=\n", "README.md": "shop\n"}}
        self.asked: list[str] = []
        self.down = False

    async def fetch(self, repo, ref):
        self.asked.append(ref)
        if self.down:
            raise executor.RepoFileError("연결이 거부됐어요.")
        if ref not in self.refs:
            raise executor.RefNotFound(f"저장소에 {ref}가 없어요.")
        return [{"path": p, "content": c} for p, c in self.refs[ref].items()], f"c{len(self.asked):04d}"


@pytest.fixture
def repo(monkeypatch):
    fake = FakeRepo()
    monkeypatch.setattr(repofiles, "fetch", fake.fetch)
    return fake


def _job(client, name: str, detect: bool = False, **extra) -> dict:
    inv = client.get("/api/inventory").json()[0]["name"]
    envs = client.get("/api/envs").json()
    body = {"name": name, "playbook": {"source": "script"}, "script": [{"name": "up", "run": "docker compose up -d"}],
            "servicePath": "/srv/shop", "inventory": inv, "targets": [], "envMode": "existing", "envName": envs[0]["name"],
            "files": [{"path": "docker-compose.yml", "content": COMPOSE.replace("shop:v1.0.0", "shop:${SHOP_TAG}")},
                      {"path": "nginx.conf", "content": "server {}\n"}],
            "repoSource": {"url": URL, "branch": "main", "path": "deploy/docker-compose.yml"}, "detectChanges": detect,
            "hook": False, "protected": False, **extra}
    r = client.post("/api/jobs", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _files(client, job: dict) -> dict[str, str]:
    return {f["path"]: f["content"] for f in client.get(f"/api/jobs/{job['id']}/files").json()}


def _run(client, job: dict, **body):
    return client.post(f"/api/jobs/{job['id']}/runs", json={"groups": [], **body})


def test_the_job_keeps_where_its_files_come_from(client, login, repo):
    job = _job(client, "repo · keep", detect=True)
    assert job["repoSource"] == {"url": URL, "branch": "main", "path": "deploy/docker-compose.yml"} and job["detectChanges"]
    # Saved again without them (an older client): both stay.
    body = {"name": job["name"], "playbook": {"source": "script"}, "script": job["script"], "servicePath": "/srv/shop",
            "inventory": job["inventory"], "targets": [], "envMode": "keep", "hook": False, "protected": False}
    again = client.put(f"/api/jobs/{job['id']}", json=body).json()
    assert again["repoSource"] == job["repoSource"] and again["detectChanges"]
    off = client.put(f"/api/jobs/{job['id']}", json=body | {"repoSource": {"url": ""}, "detectChanges": True}).json()
    assert off["repoSource"] is None and not off["detectChanges"]  # nothing to detect without a repo
    inv = job["inventory"]
    bad = client.post("/api/jobs", json=body | {"name": "repo · bad", "inventory": inv, "envMode": "none", "files": [{"path": "a.yml", "content": "x: 1\n"}],
                                                "repoSource": {"url": URL, "path": "deploy/app.yml"}})
    assert bad.status_code == 400


def test_without_detect_changed_files_just_go_out(client, login, repo):
    job = _job(client, "repo · plain")
    assert repo.refs["main"]["deploy/docker-compose.yml"] == COMPOSE
    repo.refs["main"]["deploy/docker-compose.yml"] = COMPOSE.replace("postgres:16", "postgres:17")
    run = _run(client, job)
    assert run.status_code == 200, run.text
    assert wait_run(client, run.json()["no"])["status"] == "ok"
    files = _files(client, job)
    # The repo's files, with the version the job picks still a variable.
    assert files["docker-compose.yml"] == COMPOSE.replace("shop:v1.0.0", "shop:${SHOP_TAG}").replace("postgres:16", "postgres:17")
    assert set(files) == {"docker-compose.yml", "nginx.conf"}  # README and .env.example aren't deploy files
    history = client.get(f"/api/jobs/{job['id']}/files/history").json()
    assert history[0]["changes"]["changed"] == ["docker-compose.yml"]


def test_with_detect_a_change_needs_a_look_first(client, login, repo):
    job = _job(client, "repo · detect", detect=True)
    same = client.post(f"/api/jobs/{job['id']}/repo-check", json={}).json()
    assert same["changes"] == [] and same["detect"]
    assert _run(client, job).status_code == 200  # nothing changed: nothing to confirm

    repo.refs["main"]["deploy/nginx.conf"] = "server { listen 8080; }\n"
    before = last_run_no(client)
    refused = _run(client, job)
    assert refused.status_code == 409 and last_run_no(client) == before
    check = client.post(f"/api/jobs/{job['id']}/repo-check", json={}).json()
    assert [(c["path"], c["status"]) for c in check["changes"]] == [("nginx.conf", "changed")]
    assert "+server { listen 8080; }" in check["changes"][0]["diff"]
    assert check["newVars"] == ["DB_PASSWORD"]  # the repo's .env.example names it; the job's .env set lacks it

    repo.refs["main"]["deploy/nginx.conf"] = "server { listen 9090; }\n"  # changed again after the look
    assert _run(client, job, repoDigest=check["digest"]).status_code == 409
    check = client.post(f"/api/jobs/{job['id']}/repo-check", json={}).json()
    ok = _run(client, job, repoDigest=check["digest"])
    assert ok.status_code == 200 and wait_run(client, ok.json()["no"])["status"] == "ok"
    assert _files(client, job)["nginx.conf"] == "server { listen 9090; }\n"


def test_the_deployed_tag_picks_the_files_of_that_version(client, login, repo):
    job = _job(client, "repo · tag")
    repo.refs["v2.0.0"] = {**repo.refs["main"], "deploy/nginx.conf": "server { v2 }\n"}
    run = _run(client, job, extraTags={"SHOP": "v2.0.0"})
    assert run.status_code == 200, run.text
    assert repo.asked[-1] == "v2.0.0" and _files(client, job)["nginx.conf"] == "server { v2 }\n"
    _run(client, job, extraTags={"SHOP": "v3.0.0"})  # no such Git tag: the branch
    assert repo.asked[-2:] == ["v3.0.0", "main"] and _files(client, job)["nginx.conf"] == "server {}\n"


def test_a_repo_that_cannot_be_read_stops_the_deploy(client, login, repo):
    job = _job(client, "repo · down")
    repo.down = True
    before = last_run_no(client)
    r = _run(client, job)
    assert r.status_code == 400 and "받지 못했어요" in r.json()["detail"] and last_run_no(client) == before
    repo.down = False
    del repo.refs["main"]["deploy/docker-compose.yml"]
    assert "없어요" in _run(client, job).json()["detail"]


def test_an_auto_deploy_with_changed_files_waits_for_approval(client, login, repo, secret):  # noqa: F811
    job = _job(client, "repo · auto", detect=True, hook=True)
    repo.refs["main"]["deploy/nginx.conf"] = "server { auto }\n"
    before = last_run_no(client)
    pkg = {"action": "created", "package": {"type": "container", "name": "shop", "version": "v1.1.0", "owner": {"login": "acme"}}}
    assert send_hook(client, secret, "package", pkg).json()["queued"] == [job["name"]]
    import time

    end, runs = time.time() + 10, []
    while not runs and time.time() < end:
        runs = [r for r in client.get("/api/runs").json() if r["jobId"] == job["id"] and r["no"] > before]
        time.sleep(0.05)
    assert runs and runs[0]["status"] == "approval" and "저장소 파일 바뀜" in runs[0]["trigger"]
    assert client.post(f"/api/runs/{runs[0]['no']}/approve").status_code == 200
    assert wait_run(client, runs[0]["no"])["status"] == "ok"
    login(OWNER)


def test_a_new_image_in_the_repo_is_tracked_with_a_variable(client, login, repo):
    job = _job(client, "repo · new image")
    repo.refs["main"]["deploy/docker-compose.yml"] = COMPOSE + "  worker:\n    image: git.example/acme/shop/worker:v1.0.0\n"
    _run(client, job)
    files = _files(client, job)
    assert "image: git.example/acme/shop/worker:${WORKER_TAG}" in files["docker-compose.yml"]  # under the repo's path: built by it
    view = next(j for j in client.get("/api/jobs").json() if j["id"] == job["id"])
    assert {x["var"] for x in view["extraImages"]} >= {"SHOP", "WORKER"}
