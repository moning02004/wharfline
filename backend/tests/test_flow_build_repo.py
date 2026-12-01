"""Jobs that follow build repos, each building some of their images (app/buildrepos.py), their web links, and GET /api/hooks/status."""

import time

import pytest

from app import gitauth
from tests.conftest import DEPLOYER, OWNER, builtin_job, last_run_no, send_hook, set_session_cookie, wait_auto_run, wait_run

REPO = "acme/follow-src"
URL = f"https://git.example/{REPO}"
IMAGE = "ghcr.io/acme/follow-app"
GOOD = "Basic pusher"


@pytest.fixture
def secret(client):
    from app import githooks
    from app.db import SessionLocal

    with SessionLocal() as db:
        value = githooks.new_secret(db)
        db.commit()
    return value


@pytest.fixture
def pusher(monkeypatch):
    """The login GOOD may push to every registered repo, whatever server it is on."""
    monkeypatch.setattr(gitauth, "can_push", lambda url, auth: auth == GOOD)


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


def test_job_saves_build_repos_and_links(client, login):
    job = _job(client, "follow · save", buildRepos=[{"url": "https://git.example/Acme/Follow-Src/src/branch/main", "branch": "main"}],
               links=[{"name": "", "url": "test.domain.com"}, {"name": "관리자", "url": "https://test.domain.com/admin"}])
    # A pasted page address is cut to the repo; the only image is picked by itself.
    assert job["buildRepos"] == [{"url": "https://git.example/Acme/Follow-Src", "repo": REPO, "branch": "main",
                                  "images": [IMAGE], "on": "build", "check": False}]
    assert job["links"] == [{"name": "test.domain.com", "url": "https://test.domain.com"},
                            {"name": "관리자", "url": "https://test.domain.com/admin"}]

    inv = client.get("/api/inventory").json()[0]["name"]
    bad = client.post("/api/jobs", json=builtin_job("follow · bad", inv, IMAGE, links=[{"name": "x", "url": "javascript:alert(1)"}]))
    assert bad.status_code == 400
    for rows in ([{"url": REPO}], [{"url": "git@git.example:acme/x.git"}], [{"url": ""}], [{"url": URL}, {"url": URL + ".git"}],
                 [{"url": URL, "images": ["ghcr.io/acme/not-mine"]}], [{"url": URL, "on": "never"}]):
        r = client.post("/api/jobs", json=builtin_job("follow · bad", inv, IMAGE, buildRepos=rows))
        assert r.status_code in (400, 422), rows


def test_repo_addresses():
    from app.buildrepos import parse_url

    for addr, url in {
        "https://github.com/Acme/Web": "https://github.com/Acme/Web",
        " https://github.com/Acme/Web.git ": "https://github.com/Acme/Web",
        "https://github.com/Acme/Web/": "https://github.com/Acme/Web",
        "https://github.com/Acme/Web/tree/main/src?x=1#L3": "https://github.com/Acme/Web",
        "https://github.com/Acme/Web/releases/tag/v1": "https://github.com/Acme/Web",
        "https://user:secret-token@github.com/Acme/Web.git": "https://github.com/Acme/Web",  # the login is never kept
        "http://gitea:3000/Acme/Web/src/branch/main": "http://gitea:3000/Acme/Web",
    }.items():
        assert parse_url(addr) == (url, "acme/web"), addr
    assert parse_url("https://gitlab.com/group/sub/app/-/pipelines/3") == ("https://gitlab.com/group/sub/app", "group/sub/app")
    for addr in ("acme/web", "github.com/acme/web", "git@github.com:acme/web.git", "ssh://git@h/acme/web", "https://github.com/acme",
                 "https://h:port/a/b", "https://", ""):
        assert parse_url(addr) is None, addr


def test_deployer_cannot_change_the_build_repos(client, login):
    job = _job(client, "follow · locked", buildRepos=[{"url": URL}], editors={"groups": [], "members": [DEPLOYER]})
    login(DEPLOYER)
    body = builtin_job(job["name"], job["inventory"], f"{IMAGE}:v1.0.0", buildRepos=[{"url": "https://git.example/acme/other"}],
                       links=[{"name": "", "url": "https://x.example"}], editors={"groups": [], "members": [DEPLOYER]}, envMode="keep")
    r = client.put(f"/api/jobs/{job['id']}", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["buildRepos"] == job["buildRepos"] and r.json()["links"] == [{"name": "x.example", "url": "https://x.example"}]
    login(OWNER)


def test_build_of_the_repo_shows_and_deploys(client, login, secret):
    job = _job(client, "follow · deploy", hook=True, protected=False, buildRepos=[{"url": URL, "branch": "main"}],
               links=[{"name": "", "url": "https://test.domain.com"}])
    assert send_hook(client, secret, "workflow_run", _run(7101, "in_progress")).status_code == 200
    b = _view(client, job["id"])["build"]
    assert b and b["active"] and b["repo"] == REPO  # 빌드 중

    images = client.get(f"/api/jobs/{job['id']}/images").json()
    assert [i["ref"] for i in images] == [IMAGE] and images[0]["linked"] and images[0]["builds"][0]["runId"] == 7101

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
    job = _job(client, "follow · latest", hook=True, protected=False, buildRepos=[{"url": URL, "branch": "release"}])
    before = last_run_no(client)
    send_hook(client, secret, "workflow_run", _run(7201, "in_progress", branch="release"))
    send_hook(client, secret, "workflow_run", _run(7201, "completed", "success", branch="release"))
    run = wait_run(client, _build_run(client, job["name"], before)["no"])
    assert run["status"] == "ok" and run["tag"] == "v1.0.0"


def test_status_follows_a_commit_from_build_to_deploy(client, login, secret, pusher):
    _job(client, "follow · status", hook=True, protected=False, buildRepos=[{"url": URL, "branch": "hotfix"}],
         links=[{"name": "테스트", "url": "https://status.domain.com"}])
    set_session_cookie(client, None)  # called from a terminal: no Wharfline session, the Gitea login instead
    ask = lambda **q: client.get("/api/hooks/status", params={"repo": URL, **q}, headers={"Authorization": GOOD})  # noqa: E731

    assert client.get("/api/hooks/status", params={"repo": URL}).status_code == 401
    assert client.get("/api/hooks/status", params={"repo": REPO}, headers={"Authorization": GOOD}).status_code == 400  # no host
    nope = client.get("/api/hooks/status", params={"repo": URL}, headers={"Authorization": "Basic nope"})
    unknown = client.get("/api/hooks/status", params={"repo": "https://git.example/acme/secret"}, headers={"Authorization": GOOD})
    assert nope.status_code == unknown.status_code == 403 and nope.json() == unknown.json()  # doesn't tell what is registered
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


# ---------- images built by different repos ----------

def _event(repo: str, run_id: int, status: str, conclusion: str | None = None) -> dict:
    run = _run(run_id, status, conclusion)
    return run | {"repository": {"full_name": repo}}


def _pkg(name: str, tag: str, repo: str | None = None) -> dict:
    return {"action": "created", **({"repository": {"full_name": repo}} if repo else {}),
            "package": {"type": "container", "name": name, "version": tag, "owner": {"login": "acme"}}}


def _pair(client, n: str, rows, **extra) -> dict:
    """A job with two images: web (main) and api (API)."""
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job(
        f"pair · {n}", inv, f"ghcr.io/acme/{n}-web:v1.0.0", hook=True, buildRepos=rows,
        extraImages=[{"image": f"ghcr.io/acme/{n}-api:v1.0.0", "var": "API"}], **extra))
    assert r.status_code == 200, r.text
    return r.json()


def _row(repo: str, *names: str, **extra) -> dict:
    return {"url": f"https://git.example/{repo}", "images": [f"ghcr.io/acme/{x}" for x in names], **extra}


def _build(client, secret, repo: str, run_id: int, *pushes: tuple[str, str], named: bool = True) -> list[str]:
    """A whole build of `repo` that pushes these images; returns the jobs it queued."""
    send_hook(client, secret, "workflow_run", _event(repo, run_id, "in_progress"))
    out: list[str] = []
    for name, tag in pushes:
        out += send_hook(client, secret, "package", _pkg(name, tag, repo if named else None)).json().get("queued") or []
    return out + (send_hook(client, secret, "workflow_run", _event(repo, run_id, "completed", "success")).json().get("queued") or [])


def test_each_repo_changes_only_the_images_it_builds(client, login, secret):
    job = _pair(client, "two", [_row("acme/two-a", "two-web"), _row("acme/two-b", "two-api")])
    before = last_run_no(client)
    assert _build(client, secret, "acme/two-b", 8101, ("two-api", "v2.0.0")) == [job["name"]]
    run = wait_run(client, _build_run(client, job["name"], before)["no"])
    assert (run["status"], run["tag"], run["extraTags"]) == ("ok", "v1.0.0", {"API": "v2.0.0"})  # web stays

    assert _build(client, secret, "acme/two-a", 8102, ("two-web", "v3.0.0")) == [job["name"]]
    run = wait_run(client, _build_run(client, job["name"], run["no"])["no"])
    assert (run["status"], run["tag"], run["extraTags"]) == ("ok", "v3.0.0", {"API": "v2.0.0"})  # api stays at what runs now

    # Each image shows its own repo's build.
    send_hook(client, secret, "workflow_run", _event("acme/two-b", 8103, "in_progress"))
    builds = client.get(f"/api/jobs/{job['id']}/builds").json()
    assert builds[""]["repo"] == "acme/two-a" and builds["API"]["runId"] == 8103


def test_one_repo_may_build_several_images(client, login, secret):
    job = _pair(client, "mono", [_row("acme/mono", "mono-web", "mono-api")])
    send_hook(client, secret, "workflow_run", _event("acme/mono", 8200, "in_progress"))  # an older build, still untagged
    before = last_run_no(client)
    assert _build(client, secret, "acme/mono", 8201, ("mono-web", "v5"), ("mono-api", "v5"), named=False) == [job["name"]]
    run = wait_run(client, _build_run(client, job["name"], before)["no"])
    assert (run["status"], run["tag"], run["extraTags"]) == ("ok", "v5", {"API": "v5"})
    tags = {b["runId"]: b["tag"] for b in client.get("/api/builds").json() if b["repo"] == "acme/mono"}
    assert tags == {8200: None, 8201: "v5"}  # the second image's push doesn't mark another build


def test_an_image_without_a_repo_still_deploys_on_its_tag(client, login, secret):
    job = _pair(client, "half", [_row("acme/half-a", "half-web")])
    before = last_run_no(client)
    assert send_hook(client, secret, "package", _pkg("half-web", "v9")).json()["queued"] == []  # its build will deploy it
    assert send_hook(client, secret, "package", _pkg("half-api", "v9")).json()["queued"] == [job["name"]]
    run = wait_run(client, wait_auto_run(client, job["name"], before)["no"])
    assert (run["tag"], run["extraTags"]) == ("v1.0.0", {"API": "v9"})


def test_a_tag_row_shows_builds_but_only_tags_deploy(client, login, secret):
    job = _pair(client, "tagged", [_row("acme/tagged", "tagged-web", on="tag")])
    assert _build(client, secret, "acme/tagged", 8301) == []  # e.g. a lint workflow: nothing was pushed
    assert _view(client, job["id"])["build"]["runId"] == 8301
    before = last_run_no(client)
    assert _build(client, secret, "acme/tagged", 8302, ("tagged-web", "v2"), named=False) == [job["name"]]
    run = wait_run(client, wait_auto_run(client, job["name"], before)["no"])
    build = next(b for b in client.get("/api/builds").json() if b["runId"] == 8302)
    assert run["tag"] == "v2" and run["buildId"] == build["id"]


def test_images_must_be_picked_when_there_are_several(client, login):
    inv = client.get("/api/inventory").json()[0]["name"]
    body = builtin_job("pair · unpicked", inv, "ghcr.io/acme/un-web:v1", buildRepos=[{"url": URL}],
                       extraImages=[{"image": "ghcr.io/acme/un-api:v1", "var": "API"}])
    r = client.post("/api/jobs", json=body)
    assert r.status_code == 400 and "골라" in r.json()["detail"]


def test_saving_without_build_repos_keeps_them(client, login):
    """The playbook editor doesn't send them."""
    job = _pair(client, "keep", [_row("acme/keep", "keep-api")])
    body = builtin_job(job["name"], job["inventory"], "ghcr.io/acme/keep-web:v1.0.0", envMode="keep", hook=True,
                       extraImages=[{"image": "ghcr.io/acme/keep-api:v1.0.0", "var": "API"}])
    assert client.put(f"/api/jobs/{job['id']}", json=body).json()["buildRepos"] == job["buildRepos"]
    # The image it built is gone and two others are left: nobody knows which one it builds now.
    body["extraImages"] = [{"image": "ghcr.io/acme/keep-other:v1.0.0", "var": "OTHER"}]
    row = client.put(f"/api/jobs/{job['id']}", json=body).json()["buildRepos"][0]
    assert row["check"] and row["images"] == []


def test_a_job_that_needs_a_check_does_not_deploy_until_saved(client, login, secret):
    from app import models as m
    from app.db import SessionLocal

    job = _pair(client, "check", [_row("acme/check", "check-web")])
    with SessionLocal() as db:
        db.get(m.Job, job["id"]).build_repos = [{"url": "", "repo": "acme/check", "branch": None, "images": [], "on": "build", "check": True}]
        db.commit()
    assert _build(client, secret, "acme/check", 8401, ("check-web", "v2"), ("check-api", "v2")) == []
    assert _view(client, job["id"])["build"]["runId"] == 8401  # still shown

    body = builtin_job(job["name"], job["inventory"], "ghcr.io/acme/check-web:v1.0.0", envMode="keep", hook=True,
                       extraImages=[{"image": "ghcr.io/acme/check-api:v1.0.0", "var": "API"}],
                       buildRepos=[{"url": "acme/check", "images": ["ghcr.io/acme/check-api"]}])  # no address was known: the path may stay
    saved = client.put(f"/api/jobs/{job['id']}", json=body)
    assert saved.status_code == 200 and not saved.json()["buildRepos"][0]["check"]
    before = last_run_no(client)
    assert _build(client, secret, "acme/check", 8402, ("check-api", "v3")) == [job["name"]]
    run = wait_run(client, _build_run(client, job["name"], before)["no"])
    assert (run["tag"], run["extraTags"]) == ("v1.0.0", {"API": "v3"})


def test_images_sharing_a_version_are_picked_together():
    from app.buildrepos import pick_images, refit

    extras = [{"ref": "x/web", "var": "APP"}, {"ref": "x/api", "var": "APP"}, {"ref": "x/redis", "var": ""}]
    with pytest.raises(ValueError, match="함께"):
        pick_images(["x/web"], "build", None, extras)
    assert pick_images(["x/web"], "tag", None, extras) == ["x/web"]
    assert pick_images(["x/api", "x/web"], "build", None, extras) == ["x/web", "x/api"]
    with pytest.raises(ValueError, match="골라"):  # one version, but the repo may build the other image
        pick_images([], "build", "x/main", [{"ref": "x/redis", "var": ""}])
    assert pick_images([], "build", None, [{"ref": "x/a", "var": ""}, {"ref": "x/b", "var": ""}]) == []  # no version to pick
    row = {"url": "", "repo": "a/b", "branch": None, "images": ["x/old"], "on": "build", "check": False}
    assert refit([row], "x/new", [])[0] == {**row, "images": ["x/new"]}


def test_a_test_build_shows_but_never_deploys(client, login, secret, monkeypatch):
    import asyncio

    from app.routers import integrations

    job = _pair(client, "trial", [_row("acme/trial", "trial-web", branch="main")])
    before, real = last_run_no(client), asyncio.sleep
    monkeypatch.setattr(integrations.asyncio, "sleep", lambda _s: real(0))
    for provider in ("gitea", "github", "gitlab"):
        asyncio.run(integrations._simulate("acme/trial", "git.example", "main", False, provider))
        b = _view(client, job["id"])["build"]
        assert b["status"] == "success" and b["provider"] == provider and b["tag"].startswith("wharfline-test-")
    assert last_run_no(client) == before
    assert client.post("/api/integrations/git/test", json={"jobId": job["id"], "repo": "acme/other"}).status_code == 400


# ---------- the same owner/name on two hosts ----------

def _on(host: str, repo: str, run_id: int, status: str, conclusion: str | None = None) -> dict:
    """A workflow_run event as the Git host at `host` sends it."""
    run = _run(run_id, status, conclusion)["workflow_run"] | {"html_url": f"https://{host}/{repo}/actions/runs/{run_id}"}
    return {"repository": {"full_name": repo, "html_url": f"https://{host}/{repo}"}, "workflow_run": run}


def test_the_same_repo_name_on_another_host_is_another_repo(client, login, secret):
    inv = client.get("/api/inventory").json()[0]["name"]
    jobs = {}
    for host in ("github.com", "git.example"):
        r = client.post("/api/jobs", json=builtin_job(f"host · {host}", inv, f"ghcr.io/acme/host-{host.split('.')[0]}:v1.0.0", hook=True,
                                                      buildRepos=[{"url": f"https://{host}/acme/twin"}]))
        assert r.status_code == 200, r.text
        jobs[host] = r.json()
    # Both hosts happen to use the same run id: two builds, not one overwriting the other.
    send_hook(client, secret, "workflow_run", _on("github.com", "acme/twin", 8501, "in_progress"), provider="github")
    send_hook(client, secret, "workflow_run", _on("git.example", "acme/twin", 8501, "in_progress"))
    for host, provider in (("github.com", "github"), ("git.example", "gitea")):
        b = _view(client, jobs[host]["id"])["build"]
        assert b["provider"] == provider and b["url"].startswith(f"https://{host}/")
    out = send_hook(client, secret, "workflow_run", _on("git.example", "acme/twin", 8501, "completed", "success")).json()
    assert out["queued"] == ["host · git.example"]
    assert _view(client, jobs["github.com"]["id"])["build"]["active"]  # GitHub's still runs
    out = send_hook(client, secret, "workflow_run", _on("github.com", "acme/twin", 8501, "completed", "success"), provider="github").json()
    assert out["queued"] == ["host · github.com"]


def test_a_push_goes_to_the_build_and_images_of_its_own_host(client, login, secret):
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job("host · push", inv, "ghcr.io/acme/push-app:v1.0.0", hook=True,
                                                  buildRepos=[{"url": "https://github.com/acme/push", "on": "tag"}]))
    assert r.status_code == 200, r.text
    send_hook(client, secret, "workflow_run", _on("github.com", "acme/push", 8601, "in_progress"), provider="github")
    send_hook(client, secret, "workflow_run", _on("git.example", "acme/push", 8602, "in_progress"))
    pkg = _pkg("push-app", "v2", "acme/push")
    pkg["repository"]["html_url"] = "https://git.example/acme/push"
    assert "tags" not in send_hook(client, secret, "package", pkg).json()  # the Gitea's image, not ghcr.io's
    pkg = _pkg("push-app", "v3", "acme/push")
    pkg["repository"]["html_url"] = "https://github.com/acme/push"
    assert send_hook(client, secret, "package", pkg).json()["queued"] == []  # its build still runs
    out = send_hook(client, secret, "workflow_run", _on("github.com", "acme/push", 8601, "completed", "success"), provider="github")
    assert out.json()["queued"] == ["host · push"]
    tags = {b["runId"]: (b["host"], b["tag"]) for b in client.get("/api/builds").json() if b["repo"] == "acme/push"}
    assert tags == {8601: ("github.com", "v3"), 8602: ("git.example", "v2")}


def test_events_without_a_host_find_their_build(client, login, secret):
    send_hook(client, secret, "workflow_run", _on("git.example", "acme/nohost", 8701, "in_progress"))
    step = {"repository": {"full_name": "acme/nohost"}, "workflow_job": {"run_id": 8701, "name": "build", "status": "in_progress"}}
    send_hook(client, secret, "workflow_job", step)
    send_hook(client, secret, "workflow_job", {**step, "workflow_job": {**step["workflow_job"], "run_id": 8702}})  # the first news of 8702
    send_hook(client, secret, "workflow_run", _on("git.example", "acme/nohost", 8702, "completed", "success"))
    builds = {(b["runId"], b["host"], b["status"]) for b in client.get("/api/builds").json() if b["repo"] == "acme/nohost"}
    assert builds == {(8701, "git.example", "in_progress"), (8702, "git.example", "success")}


def test_a_wrong_address_is_noted_in_the_activity(client, login, secret):
    _job(client, "host · typo", buildRepos=[{"url": "https://git.internal:3000/acme/typo"}])

    def notes() -> int:
        from sqlalchemy import func, select

        from app import models as m
        from app.db import SessionLocal

        with SessionLocal() as db:
            return db.scalar(select(func.count()).select_from(m.Activity).where(m.Activity.action == "빌드 레포 주소 확인"))

    before = notes()
    send_hook(client, secret, "workflow_run", _on("git.example", "acme/typo", 8801, "in_progress"))
    assert notes() == before + 1
    send_hook(client, secret, "workflow_run", _on("git.internal:3000", "acme/typo", 8802, "in_progress"))
    send_hook(client, secret, "workflow_run", _on("git.example", "acme/typo", 8803, "in_progress"))
    assert notes() == before + 1  # builds do come from the job's address: the other host is just another repo


def test_hosts_are_compared_without_scheme_and_usual_port():
    from app.buildrepos import host_of, names

    for url in ("https://Git.Example/a/b", "http://git.example/a/b", "https://git.example:443/a/b", "http://git.example:80/x"):
        assert host_of(url) == "git.example"
    assert host_of("http://git.example:3000/a/b") == "git.example:3000" and host_of("https://www.github.com/a/b") == "github.com"
    assert host_of("") == host_of(None) == host_of("a/b") == host_of("https://h:port/a") == ""
    row = {"url": "https://github.com/a/b", "repo": "a/b"}
    assert names(row, "a/b", "github.com") and not names(row, "a/b", "git.example") and not names(row, "a/b", "")
    assert names({"url": "", "repo": "a/b"}, "a/b", "git.example")  # no address to compare


def test_status_keeps_the_same_name_on_two_hosts_apart(client, login, secret, monkeypatch):
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job("host · private", inv, "ghcr.io/acme/mirror:v1", links=[{"name": "", "url": "https://private.domain.com"}],
                                                  buildRepos=[{"url": "https://github.com/Acme/mirror"}]))
    assert r.status_code == 200, r.text
    send_hook(client, secret, "workflow_run", _on("github.com", "acme/mirror", 8901, "in_progress"), provider="github")
    asked: list[str] = []
    monkeypatch.setattr(gitauth, "can_push", lambda url, auth: asked.append(url) or True)
    set_session_cookie(client, None)

    def ask(repo: str):
        return client.get("/api/hooks/status", params={"repo": repo}, headers={"Authorization": GOOD})

    for repo in ("https://git.example/acme/mirror", "http://github.com.evil.example/acme/mirror", "https://github.com:8443/acme/mirror"):
        assert ask(repo).status_code == 403
    assert asked == []  # the login never leaves for an address nobody registered
    assert ask("https://github.com/acme/mirror.git").json()["state"] == "building"
    assert asked == ["https://github.com/Acme/mirror"]  # the registered address, not the request's
    login(OWNER)


def test_a_login_is_not_sent_over_http_when_asked_for_https(client, login):
    from app import githooks
    from app.db import SessionLocal

    _job(client, "host · http", buildRepos=[{"url": "http://plain.example/acme/plain"}])
    with SessionLocal() as db:
        assert githooks.registered_address(db, "https://plain.example/acme/plain") is None
        assert githooks.registered_address(db, "http://plain.example/acme/plain") == "http://plain.example/acme/plain"
        assert githooks.registered_address(db, "acme/plain") is None
    _job(client, "host · https", buildRepos=[{"url": "https://plain.example/acme/plain"}])
    with SessionLocal() as db:
        for asked in ("https", "http"):
            assert githooks.registered_address(db, f"{asked}://plain.example/acme/plain") == "https://plain.example/acme/plain"


def test_saving_without_links_keeps_them(client, login):
    """The playbook editor doesn't send them; an empty list still removes them."""
    links = [{"name": "서비스", "url": "https://keep.domain.com"}]
    job = _job(client, "follow · links", links=links)
    body = builtin_job(job["name"], job["inventory"], f"{IMAGE}:v1.0.0", envMode="keep")
    assert client.put(f"/api/jobs/{job['id']}", json=body).json()["links"] == links
    assert client.put(f"/api/jobs/{job['id']}", json=body | {"links": []}).json()["links"] == []


# ---------- migration e5b1d7a9c204 ----------

def test_migration_keeps_what_is_known_and_asks_about_the_rest():
    import importlib.util
    from pathlib import Path

    path = next((Path(__file__).parent.parent / "migrations" / "versions").glob("*_e5b1d7a9c204_*.py"))
    spec = importlib.util.spec_from_file_location("build_repos_migration", path)
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)

    assert mig.repo_url("acme/web", "https://github.com/Acme/Web/actions/runs/7") == "https://github.com/Acme/Web"
    assert mig.repo_url("acme/web", "https://github.com/other/x/actions/runs/7") == "" and mig.repo_url("acme/web", None) == ""

    api, redis = {"ref": "x/api", "var": "API"}, {"ref": "x/redis", "var": ""}

    def rows(repo, image, extras, source):
        return [(r["repo"], r["images"], r["on"], r["check"]) for r in mig.rows_for_job(repo, None, image, extras, source, {})]

    assert rows(None, "x/web", [api], {}) == []
    # Image links only showed builds, and tags deployed: both stay so.
    assert rows(None, "x/web", [api], {"x/web": "a/web", "x/api": "a/api"}) == [("a/web", ["x/web"], "tag", False), ("a/api", ["x/api"], "tag", False)]
    # A job's build repo with one image, or with one version that nothing contradicts.
    assert rows("a/web", "x/web", [], {}) == [("a/web", ["x/web"], "build", False)]
    assert rows("a/web", "x/web", [redis], {}) == [("a/web", ["x/web"], "build", False)]
    assert rows("a/web", None, [redis], {}) == [("a/web", ["x/redis"], "build", False)]
    assert rows("a/web", None, [redis, {"ref": "x/pg", "var": ""}], {}) == [("a/web", [], "build", False)]
    # Several versions: only when every image is linked.
    assert rows("a/api", "x/web", [api], {"x/web": "a/web", "x/api": "a/api"}) == [("a/api", ["x/api"], "build", False), ("a/web", ["x/web"], "tag", False)]
    assert rows("a/api", "x/web", [api], {}) == [("a/api", [], "build", True)]
    assert rows("a/api", "x/web", [api], {"x/api": "a/api"}) == [("a/api", [], "build", True)]
    assert rows("a/other", "x/web", [redis], {"x/web": "a/web"}) == [("a/other", [], "build", True), ("a/web", ["x/web"], "tag", False)]
