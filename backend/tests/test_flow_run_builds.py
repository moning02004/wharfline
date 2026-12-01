"""Builds that share one auto-deploy: which were deployed and which were replaced (run_builds, GET /api/hooks/status)."""

import time

import pytest

from app import deploystatus, envhook, runner
from tests.conftest import OWNER, builtin_job, last_run_no, send_hook, set_session_cookie, wait_run
from tests.test_flow_build_repo import GOOD, _pkg, _row, secret  # noqa: F401


@pytest.fixture
def batched(monkeypatch):
    """Auto-deploys wait a moment, so builds close together share a run. A build with no run is reported at once."""
    monkeypatch.setattr(runner, "AUTO_DELAY", 0.6)
    monkeypatch.setattr(deploystatus, "WAIT_WINDOW", 0)


@pytest.fixture
def ask(client, login, monkeypatch):
    """GET /api/hooks/status as someone who may read every repo of the Gitea at git.example."""
    def fake_get(base, path, auth):
        return 200, {"login": "hong"} if path == "user" else {"html_url": "https://git.example/" + path.removeprefix("repos/"), "permissions": {"pull": True}}

    monkeypatch.setenv("WHARFLINE_GITEA_URL", "http://gitea:3000")
    monkeypatch.setattr(envhook, "gitea_get", fake_get)

    def call(repo: str, sha: str) -> dict:
        set_session_cookie(client, None)
        r = client.get("/api/hooks/status", params={"repo": repo, "sha": sha}, headers={"Authorization": GOOD})
        assert r.status_code == 200, r.text
        login(OWNER)
        return r.json()

    return call


def _job(client, n: str, rows: list[dict], main: str | None = None, extras: list[tuple[str, str]] = (), **more) -> dict:
    inv = client.get("/api/inventory").json()[0]["name"]
    r = client.post("/api/jobs", json=builtin_job(
        f"batch · {n}", inv, f"ghcr.io/acme/{main or n + '-web'}:v1.0.0", hook=True, buildRepos=rows,
        extraImages=[{"image": f"ghcr.io/acme/{name}:v1.0.0", "var": var} for name, var in extras], **more))
    assert r.status_code == 200, r.text
    return r.json()


def _build(client, secret, repo: str, run_id: int, sha: str, *pushes: tuple[str, str]) -> list[str]:
    def event(status: str, conclusion: str | None = None) -> dict:
        run = {"id": run_id, "run_number": run_id, "name": "image", "head_branch": "main", "head_sha": sha, "status": status,
               "html_url": f"https://git.example/{repo}/actions/runs/{run_id}"}
        return {"repository": {"full_name": repo}, "workflow_run": run | ({"conclusion": conclusion} if conclusion else {})}

    send_hook(client, secret, "workflow_run", event("in_progress"))
    queued: list[str] = []
    for name, tag in pushes:
        queued += send_hook(client, secret, "package", _pkg(name, tag, repo)).json().get("queued") or []
    return queued + (send_hook(client, secret, "workflow_run", event("completed", "success")).json().get("queued") or [])


def _only_run(client, job: dict, after: int) -> dict:
    """The job's one run after `after`, once it has ended."""
    end = time.time() + 10
    while time.time() < end:
        if runs := [r for r in client.get("/api/runs").json() if r["jobId"] == job["id"] and r["no"] > after]:
            done = wait_run(client, runs[0]["no"])
            assert len([r for r in client.get("/api/runs").json() if r["jobId"] == job["id"] and r["no"] > after]) == 1
            return done
        time.sleep(0.05)
    raise AssertionError("no run")


def test_two_repos_in_one_run_are_both_deployed(client, login, secret, batched, ask):
    job = _job(client, "both", [_row("acme/both-a", "both-web"), _row("acme/both-b", "both-api")], extras=[("both-api", "API")])
    before = last_run_no(client)
    _build(client, secret, "acme/both-a", 9101, "a1a1a1a1", ("both-web", "v2"))
    _build(client, secret, "acme/both-b", 9102, "b1b1b1b1", ("both-api", "v3"))
    run = _only_run(client, job, before)
    assert (run["status"], run["tag"], run["extraTags"]) == ("ok", "v2", {"API": "v3"})
    for repo, sha, image in (("acme/both-a", "a1a1a1a1", "both-web"), ("acme/both-b", "b1b1b1b1", "both-api")):
        st = ask(repo, sha)
        assert (st["state"], st["done"], st["ok"], st["supersededBy"]) == ("deployed", True, True, None)
        assert st["deploys"][0]["no"] == run["no"]
        assert st["deploys"][0]["images"] == [{"image": f"ghcr.io/acme/{image}", "status": "ok", "supersededBy": None}]


def test_an_older_commit_of_the_same_image_is_superseded(client, login, secret, batched, ask):
    job = _job(client, "same", [_row("acme/same", "same-web")])
    before = last_run_no(client)
    _build(client, secret, "acme/same", 9201, "c1c1c1c1", ("same-web", "v2"))
    _build(client, secret, "acme/same", 9202, "c2c2c2c2", ("same-web", "v3"))
    run = _only_run(client, job, before)
    assert run["tag"] == "v3"
    old, new = ask("acme/same", "c1c1c1c1"), ask("acme/same", "c2c2c2c2")
    assert (new["state"], new["ok"]) == ("deployed", True)
    assert (old["state"], old["done"], old["ok"]) == ("superseded", True, False)
    assert old["deploys"][0]["status"] == "superseded"
    by = old["supersededBy"]
    assert (by["sha"], by["number"], by["no"], by["status"]) == ("c2c2c2c2", 9202, run["no"], "ok")


def test_a_build_replaced_for_one_of_its_images_is_not_deployed(client, login, secret, batched, ask):
    job = _job(client, "part", [_row("acme/part-all", "part-web", "part-api"), _row("acme/part-api", "part-api")], extras=[("part-api", "API")])
    before = last_run_no(client)
    _build(client, secret, "acme/part-all", 9301, "d1d1d1d1", ("part-web", "v2"), ("part-api", "v2"))
    _build(client, secret, "acme/part-api", 9302, "d2d2d2d2", ("part-api", "v3"))
    run = _only_run(client, job, before)
    assert (run["tag"], run["extraTags"]) == ("v2", {"API": "v3"})
    st = ask("acme/part-all", "d1d1d1d1")
    assert (st["state"], st["done"], st["ok"]) == ("partly_deployed", True, False)
    images = {x["image"]: x for x in st["deploys"][0]["images"]}
    assert images["ghcr.io/acme/part-web"]["status"] == "ok" and images["ghcr.io/acme/part-api"]["status"] == "superseded"
    # The other repo's commit isn't told: access to that repo was never checked.
    by = images["ghcr.io/acme/part-api"]["supersededBy"]
    assert by["no"] == run["no"] and by["sha"] is None and by["url"] is None and "d2d2d2d2" not in str(st)
    assert ask("acme/part-api", "d2d2d2d2")["state"] == "deployed"


def test_a_tag_pushed_by_an_unknown_build_replaces_too(client, login, secret, batched, ask):
    job = _job(client, "unknown", [_row("acme/unknown", "unknown-web", on="tag")])
    before = last_run_no(client)
    assert _build(client, secret, "acme/unknown", 9401, "e1e1e1e1", ("unknown-web", "v2")) == [job["name"]]
    send_hook(client, secret, "package", _pkg("unknown-web", "v3"))  # by hand: no untagged build is left to take it
    assert _only_run(client, job, before)["tag"] == "v3"
    st = ask("acme/unknown", "e1e1e1e1")
    assert st["state"] == "superseded" and st["supersededBy"]["sha"] is None


def test_a_failed_shared_run_fails_only_for_what_it_deployed(client, login, secret, batched, ask):
    from app import models as m
    from app.db import SessionLocal

    job = _job(client, "fail", [_row("acme/fail", "fail-web")])
    before = last_run_no(client)
    _build(client, secret, "acme/fail", 9501, "f1f1f1f1", ("fail-web", "v2"))
    _build(client, secret, "acme/fail", 9502, "f2f2f2f2", ("fail-web", "v3"))
    run = _only_run(client, job, before)
    with SessionLocal() as db:
        db.get(m.Run, run["no"]).status = "bad"
        db.commit()
    assert ask("acme/fail", "f2f2f2f2")["state"] == "deploy_failed"
    old = ask("acme/fail", "f1f1f1f1")
    assert old["state"] == "superseded" and old["supersededBy"]["status"] == "failed"


def test_an_approval_keeps_every_build(client, login, secret, batched, ask):
    job = _job(client, "approve", [_row("acme/appr-a", "approve-web"), _row("acme/appr-b", "approve-api")],
               extras=[("approve-api", "API")], protected=True)
    before = last_run_no(client)
    _build(client, secret, "acme/appr-a", 9601, "abab0001", ("approve-web", "v2"))
    _build(client, secret, "acme/appr-b", 9602, "abab0002", ("approve-api", "v2"))
    end = time.time() + 10
    while not (runs := [r for r in client.get("/api/runs").json() if r["jobId"] == job["id"] and r["no"] > before]) and time.time() < end:
        time.sleep(0.05)
    for repo, sha in (("acme/appr-a", "abab0001"), ("acme/appr-b", "abab0002")):
        assert ask(repo, sha)["state"] == "waiting_approval"
    assert client.post(f"/api/runs/{runs[0]['no']}/approve").status_code == 200
    wait_run(client, runs[0]["no"])
    for repo, sha in (("acme/appr-a", "abab0001"), ("acme/appr-b", "abab0002")):
        assert ask(repo, sha)["state"] == "deployed"


def test_images_that_share_a_version_replace_each_other():
    from app.buildrepos import build_targets, image_targets
    from app.runner import run_builds

    extras = [{"ref": "x/web", "var": "APP"}, {"ref": "x/api", "var": "APP"}, {"ref": "x/redis", "var": ""}]
    web, api, redis = (image_targets(r, None, extras) for r in ("x/web", "x/api", "x/redis"))
    assert web[0][0] == api[0][0] != redis[0][0]

    def rows(*pushes):
        return [(r["build_id"], r["image"], r["replaced"], r["replaced_by"])
                for r in run_builds([(key, ref, build) for targets, build in pushes for key, ref in targets])]

    assert rows((web, 1), (api, 2)) == [(1, "x/web", True, 2), (2, "x/api", False, None)]
    assert rows((web, 1), (api, 1)) == [(1, "x/web", False, None), (1, "x/api", False, None)]
    assert rows((web, 1), (redis, 2)) == [(1, "x/web", False, None), (2, "x/redis", False, None)]
    assert rows((web, 1), (web, 2), (web, 3)) == [(1, "x/web", True, 3), (2, "x/web", True, 3), (3, "x/web", False, None)]
    assert rows((web, 1), (web, 2), (web, 1)) == [(1, "x/web", False, None), (2, "x/web", True, 1)]
    assert rows((web, 1), (web, None)) == [(1, "x/web", True, None)]

    # Rows that name no image: each repo is its own, a newer build of the same one replaces the older.
    a, b = ({"url": f"https://{h}/a/b", "repo": "a/b", "images": []} for h in ("github.com", "git.example"))
    ta, tb = build_targets([a], None, []), build_targets([b], None, [])
    assert rows((ta, 1), (tb, 2)) == [(1, "", False, None), (2, "", False, None)]
    assert rows((ta, 1), (ta, 2)) == [(1, "", True, 2), (2, "", False, None)]
