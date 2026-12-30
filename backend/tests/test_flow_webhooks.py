"""Image builds reported by Git webhooks: 빌드 중 → 완료, new tags, auto-deploy (docs/deploy-simplify.md)."""

import pytest

from tests.conftest import builtin_job, last_run_no, send_hook, wait_auto_run, wait_run

REPO = "acme/hook-demo"
IMAGE = "ghcr.io/acme/hook-demo"


@pytest.fixture
def secret(client):
    from app import githooks
    from app.db import SessionLocal

    with SessionLocal() as db:
        value = githooks.new_secret(db)
        db.commit()
    return value


@pytest.fixture
def hook_job(client, login):
    """A job on ghcr.io/acme/hook-demo with auto-deploy on, built from acme/hook-demo."""
    existing = next((j for j in client.get("/api/jobs").json() if j["name"] == "hook · demo"), None)
    if existing:
        return existing
    inv = client.get("/api/inventory").json()[0]["name"]
    job = client.post("/api/jobs", json=builtin_job("hook · demo", inv, f"{IMAGE}:v1.0.0", hook=True,
                                                      buildRepos=[{"url": f"https://git.example/{REPO}", "on": "tag"}]))
    assert job.status_code == 200, job.text
    return job.json()


def _build(client, job_id: str):
    return next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)["build"]


def _last_build(client, job_id: str):
    """The newest build in the job page's history, which keeps builds the job already deployed (the job list drops them)."""
    return client.get(f"/api/jobs/{job_id}/images").json()[0]["builds"][0]


def run_payload(run_id: int, status: str, conclusion: str | None = None) -> dict:
    run = {"id": run_id, "run_number": 7, "name": "image", "display_title": "release", "head_branch": "main", "head_sha": "abc1234def",
           "status": status, "html_url": f"https://git.example/{REPO}/actions/runs/7"}
    if conclusion:
        run["conclusion"] = conclusion
    return {"repository": {"full_name": REPO}, "workflow_run": run}


def test_gitea_build_progress_then_success_and_auto_deploy(client, login, secret, hook_job):
    assert send_hook(client, secret, "workflow_run", run_payload(5001, "queued")).status_code == 200
    b = _build(client, hook_job["id"])
    assert b["active"] and b["status"] == "queued" and b["runNumber"] == 7

    job_event = {"repository": {"full_name": REPO}, "workflow_job": {"run_id": 5001, "name": "build", "status": "in_progress",
                                                                     "steps": [{"name": "Build and push", "status": "in_progress"}]}}
    send_hook(client, secret, "workflow_job", job_event)
    b = _build(client, hook_job["id"])
    assert b["status"] == "in_progress" and b["step"] == "Build and push"  # 빌드 중

    before = last_run_no(client)
    pkg = {"action": "created", "package": {"type": "container", "name": "hook-demo", "version": "v1.0.1", "owner": {"login": "acme"}}}
    r = send_hook(client, secret, "package", pkg).json()
    assert r["tags"] == [f"{IMAGE}:v1.0.1"]
    assert r["queued"] == []  # the build still runs

    r = send_hook(client, secret, "workflow_run", run_payload(5001, "completed", "success")).json()
    assert r["queued"] == ["hook · demo"]  # auto-deploy queued for the job with 자동 배포 on
    b = _last_build(client, hook_job["id"])
    assert b["status"] == "success" and not b["active"] and b["tag"] == "v1.0.1"  # 빌드 성공 → v1.0.1

    run = wait_run(client, wait_auto_run(client, "hook · demo", before)["no"])
    assert run["status"] == "ok" and run["tag"] == "v1.0.1" and run["trigger"] == "새 이미지 push"


def test_failed_build(client, login, secret, hook_job):
    send_hook(client, secret, "workflow_run", run_payload(5002, "in_progress"))
    assert _build(client, hook_job["id"])["status"] == "in_progress"
    send_hook(client, secret, "workflow_run", run_payload(5002, "completed", "failure"))
    b = _build(client, hook_job["id"])
    assert b["status"] == "failure" and not b["active"]


def _stored(run_id: int):
    from sqlalchemy import select

    from app import models as m
    from app.db import SessionLocal

    with SessionLocal() as db:
        b = db.scalar(select(m.Build).where(m.Build.repo == REPO, m.Build.run_id == run_id))
        return b.status, b.attempt


def gh_run(run_id: int, status: str, conclusion: str | None = None, attempt: int = 1) -> dict:
    p = run_payload(run_id, status, conclusion)
    p["workflow_run"]["run_attempt"] = attempt
    return p


def gh_job(run_id: int, status: str, attempt: int = 1) -> dict:
    return {"repository": {"full_name": REPO}, "workflow_job": {"run_id": run_id, "run_attempt": attempt, "name": "build", "status": status,
                                                              "steps": [{"name": "Build and push", "status": "in_progress"}]}}


def test_a_github_event_that_arrives_late_does_not_bring_a_cancelled_build_back(client, login, secret, hook_job):
    # GitHub doesn't deliver webhooks in order: after a cancel, a job's "in progress" or the run's "queued" may come last.
    send_hook(client, secret, "workflow_run", gh_run(7001, "in_progress"), "github")
    send_hook(client, secret, "workflow_run", gh_run(7001, "completed", "cancelled"), "github")
    send_hook(client, secret, "workflow_job", gh_job(7001, "in_progress"), "github")
    send_hook(client, secret, "workflow_run", gh_run(7001, "queued"), "github")
    assert _stored(7001) == ("cancelled", 1)
    assert not (_build(client, hook_job["id"]) or {}).get("active")

    # Re-run: attempt 2 runs and ends; a late event of attempt 1 changes nothing
    send_hook(client, secret, "workflow_job", gh_job(7001, "in_progress", attempt=2), "github")
    assert _stored(7001) == ("in_progress", 2)
    send_hook(client, secret, "workflow_run", gh_run(7001, "completed", "cancelled", attempt=1), "github")
    assert _stored(7001) == ("in_progress", 2)
    send_hook(client, secret, "workflow_run", gh_run(7001, "completed", "failure", attempt=2), "github")
    assert _stored(7001) == ("failure", 2)


def test_a_github_build_from_before_attempts_were_kept_can_still_be_re_run(client, login, secret, hook_job):
    send_hook(client, secret, "workflow_run", run_payload(7002, "completed", "failure"), "github")  # no run_attempt
    assert _stored(7002) == ("failure", None)
    send_hook(client, secret, "workflow_job", gh_job(7002, "in_progress", attempt=1), "github")
    assert _stored(7002) == ("failure", None)  # attempt 1 already ended
    send_hook(client, secret, "workflow_run", gh_run(7002, "in_progress", attempt=2), "github")
    assert _stored(7002) == ("in_progress", 2)
    send_hook(client, secret, "workflow_run", gh_run(7002, "completed", "cancelled", attempt=2), "github")  # leave nothing running
    assert _stored(7002) == ("cancelled", 2)


def test_a_build_left_running_can_be_ended_by_hand(client, login, secret, hook_job):
    import time

    from sqlalchemy import update

    from app import models as m
    from app.db import SessionLocal

    send_hook(client, secret, "workflow_run", run_payload(7101, "in_progress"))
    pkg = {"action": "created", "package": {"type": "container", "name": "hook-demo", "version": "v7.1.0", "owner": {"login": "acme"}}}
    send_hook(client, secret, "package", pkg)
    with SessionLocal() as db:  # its end never came: last heard of two days ago, older than every other build
        db.execute(update(m.Build).where(m.Build.run_id == 7101).values(updated_at=time.time() - 2 * 86400))
        db.commit()
    listed = client.get("/api/builds").json()
    mine = next(b for b in listed if b["runId"] == 7101)  # still listed, with the running ones first
    assert mine["active"] and all(b["active"] for b in listed[: listed.index(mine) + 1])
    assert mine["repoUrl"] == f"https://git.example/{REPO}"  # the run's address up to the repo
    assert mine["pushed"] == [{"image": IMAGE, "tag": "v7.1.0"}]

    bid = mine["id"]
    assert client.post(f"/api/builds/{bid}/end", json={"status": "success"}).status_code == 422  # only 취소 or 실패
    r = client.post(f"/api/builds/{bid}/end", json={"status": "cancelled"})
    assert r.status_code == 200 and r.json()["status"] == "cancelled" and not r.json()["active"]
    assert _stored(7101)[0] == "cancelled"
    assert client.post(f"/api/builds/{bid}/end", json={"status": "failure"}).status_code == 409  # already ended
    act = client.get("/api/activity").json()
    rows = act if isinstance(act, list) else act.get("items", [])
    assert any("빌드 상태 변경" in str(x) and "올린 이미지 1개는 배포하지 않았어요" in str(x) for x in rows)
    assert client.post("/api/builds/999999/end", json={"status": "cancelled"}).status_code == 404


def test_a_build_ended_by_hand_still_follows_what_github_says_next(client, login, secret, hook_job):
    send_hook(client, secret, "workflow_run", gh_run(7301, "in_progress"), "github")
    pkg = {"action": "created", "package": {"type": "container", "name": "hook-demo", "version": "v7.3.0", "owner": {"login": "acme"}}}
    send_hook(client, secret, "package", pkg)
    bid = next(b for b in client.get("/api/builds").json() if b["runId"] == 7301)["id"]
    assert client.post(f"/api/builds/{bid}/end", json={"status": "cancelled"}).status_code == 200

    send_hook(client, secret, "workflow_job", gh_job(7301, "in_progress"), "github")  # it still runs after all
    assert _stored(7301) == ("in_progress", 1)

    bid = next(b for b in client.get("/api/builds").json() if b["runId"] == 7301)["id"]
    assert client.post(f"/api/builds/{bid}/end", json={"status": "failure"}).status_code == 200
    before = last_run_no(client)
    r = send_hook(client, secret, "workflow_run", gh_run(7301, "completed", "success"), "github").json()
    assert _stored(7301) == ("success", 1)
    assert r["queued"] == ["hook · demo"]  # its real end deploys what it pushed, as any end does
    run = wait_run(client, wait_auto_run(client, "hook · demo", before)["no"])
    assert run["tag"] == "v7.3.0"

    # ended by hand, then the host only repeats the end it already sent: nothing changes back
    send_hook(client, secret, "workflow_run", gh_run(7302, "completed", "cancelled"), "github")
    bid = next(b for b in client.get("/api/builds").json() if b["runId"] == 7302)["id"]
    assert client.post(f"/api/builds/{bid}/end", json={"status": "failure"}).status_code == 409


def test_overlapping_builds_show_the_newest_running_one(client, login, secret, hook_job):
    # #41 starts, then #42; #41 finishing first must not make the job look built while #42 still runs.
    send_hook(client, secret, "workflow_run", run_payload(6001, "in_progress"))
    send_hook(client, secret, "workflow_run", run_payload(6002, "in_progress"))
    b = _build(client, hook_job["id"])
    assert b["runId"] == 6002 and b["active"] and b["activeCount"] == 2

    send_hook(client, secret, "workflow_run", run_payload(6001, "completed", "success"))
    b = _build(client, hook_job["id"])
    assert b["runId"] == 6002 and b["active"] and b["activeCount"] == 1
    assert client.get(f"/api/jobs/{hook_job['id']}/builds").json()[""]["runId"] == 6002  # the deploy dialog too

    send_hook(client, secret, "workflow_run", run_payload(6002, "completed", "failure"))
    b = _build(client, hook_job["id"])
    assert b["runId"] == 6002 and b["status"] == "failure" and b["activeCount"] == 0


def test_job_page_lists_the_image_builds_and_tags(client, login, secret, hook_job):
    send_hook(client, secret, "workflow_run", run_payload(7001, "in_progress"))
    images = client.get(f"/api/jobs/{hook_job['id']}/images").json()
    assert [im["ref"] for im in images] == [IMAGE]
    im = images[0]
    assert im["linked"] and im["var"] == ""
    assert any(b["runId"] == 7001 and b["active"] for b in im["builds"])  # 빌드 중
    tag = next(t for t in im["tags"] if t["name"] == "v1.0.1")  # pushed by build 5001 earlier
    assert tag["build"]["runId"] == 5001 and tag["pushedAt"]
    send_hook(client, secret, "workflow_run", run_payload(7001, "completed", "success"))
    im = client.get(f"/api/jobs/{hook_job['id']}/images").json()[0]
    assert not any(b["active"] for b in im["builds"])  # 빌드 완료


def test_github_registry_package_records_tag(client, login, secret, hook_job):
    pkg = {"name": "hook-demo", "package_type": "CONTAINER", "owner": {"login": "acme"},
           "package_version": {"version": "sha256:aa", "container_metadata": {"tag": {"name": "v1.1.0"}}}}
    r = send_hook(client, secret, "registry_package", {"action": "published", "registry_package": pkg}, provider="github").json()
    assert r["provider"] == "github" and r["tags"] == [f"{IMAGE}:v1.1.0"]


def test_gitlab_pipeline_success_on_tag(client, login, secret):
    repo, image = "acme/lab-demo", "ghcr.io/acme/lab-demo"
    inv = client.get("/api/inventory").json()[0]["name"]
    job = client.post("/api/jobs", json=builtin_job("hook · gitlab", inv, f"{image}:v1.0.0", hook=True,
                                                    buildRepos=[{"url": f"https://gitlab.example/{repo}", "on": "tag"}])).json()
    project = {"path_with_namespace": repo, "web_url": f"https://gitlab.example/{repo}", "default_branch": "main"}

    def pipeline(status: str) -> dict:
        return {"object_kind": "pipeline", "project": project, "commit": {"title": "release"},
                "object_attributes": {"id": 9001, "iid": 3, "ref": "v1.2.0", "tag": True, "sha": "fedcba9876", "status": status}}

    send_hook(client, secret, "Pipeline Hook", pipeline("running"), provider="gitlab")
    assert _build(client, job["id"])["status"] == "in_progress"
    r = send_hook(client, secret, "Pipeline Hook", pipeline("success"), provider="gitlab").json()
    assert r["tags"] == [f"{image}:v1.2.0"]
    b = _last_build(client, job["id"])
    assert b["provider"] == "gitlab" and b["status"] == "success" and b["tag"] == "v1.2.0"


def test_latest_is_not_recorded(client, login, secret, hook_job):
    pkg = {"action": "created", "package": {"type": "container", "name": "hook-demo", "version": "latest", "owner": {"login": "acme"}}}
    assert "tags" not in send_hook(client, secret, "package", pkg).json()


def test_bad_signatures_are_rejected(client, login, secret):
    payload = run_payload(5003, "queued")
    assert send_hook(client, "wrong-secret", "workflow_run", payload).status_code == 401
    assert send_hook(client, "wrong-secret", "Pipeline Hook", {}, provider="gitlab").status_code == 401
    assert client.post("/api/hooks/git", json=payload).status_code == 400  # no Git host headers


def test_hook_rule_decides_which_tags_deploy(client, login, secret):
    from app.githooks import tag_matches

    assert tag_matches("v", "v2026.11.08-1") and tag_matches("v", "v1.2.0") and not tag_matches("v", "2026.11.08-1")
    assert tag_matches("date", "2026.11.08-1") and tag_matches("date", "v2026.11.08-2") and not tag_matches("date", "v1.2.0")
    assert tag_matches("any", "sha-77d1e0b")
    assert tag_matches("re:release-\\d+", "release-12") and not tag_matches("re:release-\\d+", "release-12a")

    inv = client.get("/api/inventory").json()[0]["name"]
    img = "ghcr.io/acme/rule-demo"
    v_job = client.post("/api/jobs", json=builtin_job("rule · v", inv, f"{img}:v1", hook=True)).json()
    d_job = client.post("/api/jobs", json=builtin_job("rule · date", inv, f"{img}:v1", hook=True, hookRule="date")).json()
    assert v_job["hookRule"] == "v" and d_job["hookRule"] == "date"
    assert client.post("/api/jobs", json=builtin_job("rule · bad", inv, f"{img}:v1", hook=True, hookRule="re:(")).status_code == 400

    def push(tag: str) -> set[str]:
        pkg = {"action": "created", "package": {"type": "container", "name": "rule-demo", "version": tag, "owner": {"login": "acme"}}}
        return set(send_hook(client, secret, "package", pkg).json().get("queued", []))

    assert push("v2026.11.08-1") == {"rule · v", "rule · date"}
    assert push("2026.11.09-1") == {"rule · date"}
    assert push("v2.0.0") == {"rule · v"}
    assert push("sha-abc1234") == set()


def test_a_test_build_tag_shows_on_the_build_but_never_lands_on_the_image(client, login, secret, hook_job):
    send_hook(client, secret, "workflow_run", run_payload(5901, "in_progress"))
    pkg = {"action": "created", "package": {"type": "container", "name": "hook-demo", "version": "wharfline-test-abc123", "owner": {"login": "acme"}}}
    r = send_hook(client, secret, "package", pkg).json()
    assert "tags" not in r and not r.get("queued")  # nothing recorded, nothing auto-deployed
    # (asked by tag: auto-deploys earlier tests queued may still start now)
    assert not [x for x in client.get("/api/runs").json() if x["tag"] == "wharfline-test-abc123"]
    assert _build(client, hook_job["id"])["tag"] == "wharfline-test-abc123"
    image = next(i for i in client.get("/api/registries").json()["images"] if i["ref"] == IMAGE)
    assert "wharfline-test-abc123" not in [t["name"] for t in image["tags"]]


def test_a_known_tag_can_be_deleted(client, login, hook_job):
    assert client.post("/api/images", json={"image": f"{IMAGE}:v9.9.9-typo"}).status_code == 200
    r = client.delete("/api/images/tags", params={"ref": IMAGE, "tag": "v9.9.9-typo"})
    assert r.status_code == 200 and "v9.9.9-typo" not in [t["name"] for t in r.json()["tags"]]
    assert client.delete("/api/images/tags", params={"ref": IMAGE, "tag": "v9.9.9-typo"}).status_code == 404


def test_webhook_build_is_announced_to_open_pages(client, login, secret, hook_job):
    from app import events

    seq = events.current()
    send_hook(client, secret, "workflow_run", run_payload(8001, "in_progress"))
    new, topics = events.since(seq)
    assert new > seq and "builds" in topics
    send_hook(client, secret, "workflow_run", run_payload(8001, "completed", "success"))
