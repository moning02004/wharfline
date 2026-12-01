"""One push, several images (Gitea Actions): build repos link themselves, and the deploy waits for the build to succeed."""

import time

import pytest

from app import runner
from tests.conftest import OWNER, builtin_job, last_run_no, send_hook, wait_run
from tests.test_flow_build_repo import secret  # noqa: F401

HOST = "git.company.example"


@pytest.fixture
def batched(monkeypatch):
    monkeypatch.setattr(runner, "AUTO_DELAY", 0.5)


@pytest.fixture
def gitea(client, login, secret):  # noqa: F811
    class Gitea:
        def run(self, repo: str, run_id: int, status: str, conclusion: str | None = None, branch: str = "main"):
            run = {"id": run_id, "run_number": run_id, "name": "build", "head_branch": branch, "head_sha": f"abc{run_id}", "status": status,
                   "html_url": f"https://{HOST}/{repo}/actions/runs/{run_id}"} | ({"conclusion": conclusion} if conclusion else {})
            return send_hook(client, secret, "workflow_run", {"repository": self.repository(repo), "workflow_run": run}).json()

        def step(self, repo: str, run_id: int):
            job = {"run_id": run_id, "name": "build", "status": "in_progress", "steps": [{"name": "push", "status": "in_progress"}]}
            return send_hook(client, secret, "workflow_job", {"repository": self.repository(repo), "workflow_job": job}).json()

        def push(self, image: str, tag: str, repo: str | None = None):
            pkg = {"action": "created", "package": {"type": "container", "name": image, "version": tag, "owner": {"login": "acme"}}}
            return send_hook(client, secret, "package", pkg | ({"repository": self.repository(repo)} if repo else {})).json()

        @staticmethod
        def repository(repo: str) -> dict:
            return {"full_name": repo, "html_url": f"https://{HOST}/{repo}"}

    return Gitea()


def _ref(name: str, registry: str = HOST) -> str:
    return f"{registry}/acme/{name}"


def _job(client, n: str, names: list[str], registry: str = HOST, rows=None, **extra) -> dict:
    """A job whose main image is the first name; the others are API0, API1, …"""
    inv = client.get("/api/inventory").json()[0]["name"]
    body = builtin_job(f"auto · {n}", inv, f"{_ref(names[0], registry)}:v1", hook=True,
                       extraImages=[{"image": f"{_ref(x, registry)}:v1", "var": f"API{i}"} for i, x in enumerate(names[1:])], **extra)
    r = client.post("/api/jobs", json=body | ({} if rows is None else {"buildRepos": rows}))
    assert r.status_code == 200, r.text
    return r.json()


def _view(client, job: dict) -> dict:
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job["id"])


def _rows(client, job: dict) -> list[tuple]:
    return [(r["url"], r["images"], r["on"], r["check"]) for r in _view(client, job)["buildRepos"]]


def _set_rows(job: dict, rows: list[dict]) -> None:
    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        db.get(m.Job, job["id"]).build_repos = rows
        db.commit()


def _runs(client, job: dict, after: int, wait: float = 10) -> list[dict]:
    end = time.time() + wait
    while time.time() < end:
        if runs := [r for r in client.get("/api/runs").json() if r["jobId"] == job["id"] and r["no"] > after]:
            return [wait_run(client, r["no"]) for r in runs]
        time.sleep(0.05)
    return []


def test_three_images_link_themselves_and_deploy_once_when_the_build_succeeds(client, gitea, batched):
    names = ["trio-web", "trio-api", "trio-worker"]
    job, other = _job(client, "trio", names), _job(client, "trio prod", names[:2], hookRule="re:never")
    before = last_run_no(client)
    gitea.run("acme/trio", 101, "in_progress")
    for name in names:
        assert gitea.push(name, "v2", "acme/trio")["queued"] == []  # the build still runs
    url = f"https://{HOST}/acme/trio"
    assert _rows(client, job) == [(url, [_ref(n) for n in names], "tag", False)]
    assert _rows(client, other) == [(url, [_ref(n) for n in names[:2]], "tag", False)]
    assert _runs(client, job, before, wait=1.2) == []

    out = gitea.run("acme/trio", 101, "completed", "success")
    assert out["queued"] == [job["name"]]
    runs = _runs(client, job, before)
    assert len(runs) == 1 and (runs[0]["status"], runs[0]["tag"], runs[0]["extraTags"]) == ("ok", "v2", {"API0": "v2", "API1": "v2"})
    assert runs[0]["buildId"] == out["build"]
    assert gitea.run("acme/trio", 101, "completed", "success").get("queued") is None  # delivered twice


def test_each_image_gets_its_own_tag(client, gitea, batched):
    job = _job(client, "tags", ["tags-web", "tags-api"])
    before = last_run_no(client)
    gitea.run("acme/tags", 111, "in_progress")
    gitea.push("tags-web", "v2", "acme/tags")
    gitea.push("tags-api", "v7", "acme/tags")
    gitea.run("acme/tags", 111, "completed", "success")
    run = _runs(client, job, before)[0]
    assert (run["tag"], run["extraTags"]) == ("v2", {"API0": "v7"})


def test_a_failed_build_deploys_nothing_and_its_rerun_deploys_everything(client, gitea, batched):
    job = _job(client, "rerun", ["re-web", "re-api"])
    before = last_run_no(client)
    gitea.run("acme/rerun", 121, "in_progress")
    gitea.push("re-web", "v2", "acme/rerun")
    assert gitea.run("acme/rerun", 121, "completed", "failure").get("queued") in (None, [])
    assert _runs(client, job, before, wait=1.2) == []

    gitea.run("acme/rerun", 121, "in_progress")  # Re-run: the same run id; re-web:v2 is pushed again but isn't new
    gitea.push("re-web", "v2", "acme/rerun")
    gitea.push("re-api", "v2", "acme/rerun")
    assert gitea.run("acme/rerun", 121, "completed", "success")["queued"] == [job["name"]]
    run = _runs(client, job, before)[0]
    assert (run["tag"], run["extraTags"]) == ("v2", {"API0": "v2"})

    gitea.run("acme/rerun", 121, "in_progress")  # rerun after a success: nothing new was pushed
    assert gitea.run("acme/rerun", 121, "completed", "success").get("queued") in (None, [])


def test_a_lint_run_deploys_nothing(client, gitea, batched):
    job = _job(client, "lint", ["lint-web"], rows=[{"url": f"https://{HOST}/acme/lint", "on": "tag"}])
    before = last_run_no(client)
    gitea.run("acme/lint", 131, "in_progress")
    assert gitea.run("acme/lint", 131, "completed", "success").get("queued") in (None, [])
    assert _runs(client, job, before, wait=1) == []


def test_without_workflow_run_events_a_push_deploys_at_once(client, gitea, batched):
    """Nobody will say when such a build ends: waiting for it would never deploy."""
    job = _job(client, "noend", ["noend-web"])
    gitea.step("acme/noend", 141)
    assert gitea.push("noend-web", "v2", "acme/noend")["queued"] == [job["name"]]
    job2 = _job(client, "unknown", ["unk-web"])
    assert gitea.push("unk-web", "v2")["queued"] == [job2["name"]]  # no repo named, no build known
    assert _rows(client, job2) == []


def test_a_branch_limits_what_deploys(client, gitea, batched):
    job = _job(client, "branch", ["branch-web"], rows=[{"url": f"https://{HOST}/acme/branch", "on": "tag", "branch": "main"}])
    for run_id, branch, tag, expect in ((151, "feature", "v2", []), (152, "main", "v3", [job["name"]])):
        gitea.run("acme/branch", run_id, "in_progress", branch=branch)
        gitea.push("branch-web", tag, "acme/branch")
        assert (gitea.run("acme/branch", run_id, "completed", "success", branch=branch).get("queued") or []) == expect


def test_a_repo_picked_once_serves_every_job_with_the_image(client, login, gitea, batched):
    first, second = _job(client, "once a", ["once-web"]), _job(client, "once b", ["once-web"])
    url = f"https://{HOST}/acme/once"
    body = builtin_job(first["name"], first["inventory"], f"{_ref('once-web')}:v1", hook=True, envMode="keep")
    assert client.put(f"/api/jobs/{first['id']}", json=body | {"buildRepos": [{"url": url, "on": "tag"}]}).status_code == 200
    expect = [(url, [_ref("once-web")], "tag", False)]
    assert _rows(client, second) == expect
    assert _rows(client, _job(client, "once c", ["once-web"])) == expect  # and a job made later
    # An event without a repo now finds its build, and waits for it.
    gitea.run("acme/once", 161, "in_progress")
    assert gitea.push("once-web", "v2")["queued"] == []
    assert len(gitea.run("acme/once", 161, "completed", "success")["queued"]) == 3
    # Taking the row out of one job stays so when it is saved again, and doesn't touch the others.
    assert client.put(f"/api/jobs/{first['id']}", json=body | {"buildRepos": []}).json()["buildRepos"] == []
    assert client.put(f"/api/jobs/{first['id']}", json=body).json()["buildRepos"] == []
    assert _rows(client, second) == expect


def test_a_link_someone_made_is_never_changed(client, gitea, batched):
    mine = f"https://{HOST}/acme/mine"
    job = _job(client, "mine", ["mine-web", "mine-api"], rows=[{"url": mine, "images": [_ref("mine-web")], "on": "build"}])
    gitea.push("mine-web", "v2", "acme/theirs")
    assert _rows(client, job) == [(mine, [_ref("mine-web")], "build", False)]
    gitea.push("mine-api", "v2", "acme/theirs")
    assert _rows(client, job)[1] == (f"https://{HOST}/acme/theirs", [_ref("mine-api")], "tag", False)


def test_an_image_of_the_same_name_in_another_registry_is_not_linked(client, gitea, batched):
    both = [_job(client, f"reg {r}", ["reg-web"], registry=r) for r in (HOST, "ghcr.io")]
    gitea.push("reg-web", "v2", "acme/reg")
    assert len(_rows(client, both[0])) == 1 and _rows(client, both[1]) == []
    others = [_job(client, f"amb {r}", ["amb-web"], registry=r) for r in ("a.example", "b.example")]
    gitea.push("amb-web", "v2", "acme/amb")
    assert [_rows(client, j) for j in others] == [[], []]  # which one was pushed isn't known


def test_migrated_rows_learn_their_address_and_images(client, gitea, batched):
    job = _job(client, "old", ["old-web", "old-api"])
    _set_rows(job, [{"url": "", "repo": "acme/old", "branch": None, "images": [], "on": "build", "check": True}])
    gitea.run("acme/old", 171, "in_progress")
    assert _rows(client, job)[0][0] == f"https://{HOST}/acme/old"
    gitea.push("old-web", "v2", "acme/old")
    gitea.push("old-api", "v2", "acme/old")
    assert _rows(client, job) == [(f"https://{HOST}/acme/old", [_ref("old-web"), _ref("old-api")], "tag", False)]
    assert gitea.run("acme/old", 171, "completed", "success")["queued"] == [job["name"]]


def test_an_address_is_not_learned_when_two_hosts_have_the_repo(client, gitea, batched, secret):  # noqa: F811
    job = _job(client, "two", ["twohosts-web"])
    run = {"id": 181, "status": "in_progress", "name": "x", "html_url": "https://github.com/acme/twohosts/actions/runs/181"}
    send_hook(client, secret, "workflow_run", {"repository": {"full_name": "acme/twohosts"}, "workflow_run": run}, provider="github")
    _set_rows(job, [{"url": "", "repo": "acme/twohosts", "branch": None, "images": [_ref("twohosts-web")], "on": "tag", "check": False}])
    gitea.run("acme/twohosts", 182, "in_progress")
    assert _rows(client, job)[0][0] == ""


def test_repos_seen_by_the_webhook_can_be_picked(client, login, gitea):
    gitea.run("acme/Seen", 191, "in_progress")
    assert f"https://{HOST}/acme/Seen" in client.get("/api/integrations/repos").json()
    from tests.conftest import DEPLOYER

    login(DEPLOYER)
    assert client.get("/api/integrations/repos").status_code == 403
    login(OWNER)


def test_a_push_never_joins_a_test_build(client, gitea, batched):
    from app import models as m
    from app.db import SessionLocal

    job = _job(client, "trialrun", ["trialrun-web"])
    gitea.run("acme/trialrun", 201, "in_progress")
    with SessionLocal() as db:
        db.query(m.Build).filter_by(repo="acme/trialrun").one().tag = "wharfline-test-abc"
        db.commit()
    assert gitea.push("trialrun-web", "v2", "acme/trialrun")["queued"] == [job["name"]]
