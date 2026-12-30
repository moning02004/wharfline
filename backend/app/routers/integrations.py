"""Git webhook receiver (Gitea, GitHub, GitLab), integration settings, and the build list."""

import asyncio
import json
import random
import re
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import autodeploy, buildrepos, deploystatus, envhook, gitauth, githooks
from .. import models as m
from .. import runner
from .. import store as s
from ..db import SessionLocal, get_db
from ..deps import build_scope, require, require_login, require_sudo
from ..ops import hold

MAX_BODY = 1024 * 1024

hooks = APIRouter(prefix="/api/hooks", tags=["hooks"])  # called by the Git host: no session, the webhook secret instead
router = APIRouter(prefix="/api", tags=["integrations"], dependencies=[Depends(require_login)])


NEEDS_CHECK = "빌드 레포가 빌드하는 이미지를 확인해야 해요"


def _queue_image(db: Session, job: m.Job, ref: str, tag: str, built: m.Build | None) -> bool:
    """Queue a job's auto-deploy of a new tag of one of its images, when its settings say so."""
    why = autodeploy.skip_reason(job, ref, tag, built)
    if why == "paused":
        s.log_act(db, "자동 배포 건너뜀", f"{job.name} · {NEEDS_CHECK}", "warn")
    if why:
        return False
    # A named image gets the new tag; a watched-only one (written tag in the file) just redeploys.
    main, extra = autodeploy.tags_for(job, ref, tag)
    if held := hold.reason(job, [(ref, tag)]):
        s.log_act(db, "자동 배포 건너뜀", f"{job.name} · {held}", "warn")
        return False
    runner.queue_auto(job.id, main, extra, built.id if built else None,
                      targets=buildrepos.image_targets(ref, job.image, job.extra_images))
    s.log_act(db, "자동 배포 예약", f"{job.name} · {ref}:{tag}")
    return True


def _hooked_jobs(db: Session) -> list[m.Job]:
    return list(db.scalars(select(m.Job).where(m.Job.hook.is_(True)).order_by(m.Job.ord)))


def auto_deploy(db: Session, released: list[tuple[m.Image, str]]) -> list[str]:
    """Queue auto-deploys for jobs with auto-deploy on, for each newly pushed release tag. Returns the job names.

    A tag whose build still runs waits for the build to succeed (auto_deploy_build), so all its images go out
    together. The tag goes to whichever watched image it belongs to (the main one or an extra one); the other
    images keep the version running now. Pushes close together go out as one run (runner.queue_auto).
    A protected job is not started: its run waits for an Owner/Admin to approve it.
    """
    queued: list[str] = []
    for img, tag in released:
        built, held = githooks.pushed_by(db, img.ref, tag)
        if not held:
            queued += [j.name for j in _hooked_jobs(db) if _queue_image(db, j, img.ref, tag, built)]
    return list(dict.fromkeys(queued))


def auto_deploy_build(db: Session, b: m.Build) -> list[str]:
    """A build just ended. When it succeeded, deploy what it pushed, and the jobs that deploy on every success.

    For the latter only the images the job says this repo builds get the build's tag, when it fits the job's rule;
    the others keep the version running now. A build with no tag known (e.g. it pushed only :latest) redeploys the
    default tag. A test build never deploys, nor does a job whose build repos need a check.
    """
    queued: list[str] = []
    held = [x for x in b.pushed or [] if x["held"]]
    label = f"{b.repo} #{b.run_number or b.run_id}"
    if githooks.is_test_tag(b.tag):
        return queued
    if b.status != "success":
        if held:  # kept: a rerun that succeeds deploys them
            s.log_act(db, "자동 배포 안 함", f"{label} · 빌드가 성공하지 않아서 올린 이미지 {len(held)}개를 배포하지 않았어요", "warn")
        return queued
    for x in held:
        queued += [j.name for j in _hooked_jobs(db) if _queue_image(db, j, x["image"], x["tag"], b)]
    b.pushed = [{**x, "held": False} for x in b.pushed or []]
    for job in githooks.jobs_of_repo(db, b.repo, b.host):
        rows = [r for r in job.build_repos if r["on"] == "build" and buildrepos.follows(r, b.repo, b.host, b.branch)]
        if not job.hook or not rows:
            continue
        if buildrepos.paused(job.build_repos):
            s.log_act(db, "자동 배포 건너뜀", f"{job.name} · {NEEDS_CHECK}", "warn")
            continue
        if b.tag and not githooks.tag_matches(job.hook_rule or "v", b.tag):
            s.log_act(db, "자동 배포 건너뜀", f"{job.name} · {label} 태그 {b.tag}가 규칙에 안 맞아요", "warn")
            continue
        tag, extra = buildrepos.build_tags(rows, job.image, job.default_tag, job.extra_images, b.tag)
        if held := hold.reason(job, runner.wanted_images(job, tag, extra)):
            s.log_act(db, "자동 배포 건너뜀", f"{job.name} · {held}", "warn")
            continue
        runner.queue_auto(job.id, tag, extra, b.id, f"빌드 성공 #{b.run_number or b.run_id}",
                          targets=buildrepos.build_targets(rows, job.image, job.extra_images))
        queued.append(job.name)
        what = ", ".join(([tag] if tag else []) + [f"{k}={v}" for k, v in extra.items()])
        s.log_act(db, "자동 배포 예약", f"{job.name} · {label}{f' → {what}' if what else ''}")
    return list(dict.fromkeys(queued))


def process(db: Session, provider: str, event: str, payload: dict) -> dict:
    """Apply one webhook event. `event` is the provider's own event name."""
    released: list[tuple[m.Image, str]] = []
    build: m.Build | None = None
    if provider == "gitlab":
        if event == "Pipeline Hook":
            build, released = githooks.handle_gitlab_pipeline(db, payload)
        elif event == "Job Hook":
            build = githooks.handle_gitlab_job(db, payload)
        else:
            return {"ignored": event}
    elif event == "workflow_run":
        build = githooks.handle_workflow_run(db, payload, provider)
    elif event == "workflow_job":
        build = githooks.handle_workflow_job(db, payload, provider)
    elif event in ("package", "registry_package"):
        released = githooks.handle_package(db, payload)
    elif event == "ping":  # GitHub and Gitea send this when the webhook is saved
        return {"pong": True}
    else:
        return {"ignored": event}
    db.commit()
    out: dict = {"build": build.id if build else None}
    queued: list[str] = []
    if released:
        out["tags"] = [f"{i.ref}:{t}" for i, t in released]
        queued += auto_deploy(db, released)
    if build is not None and getattr(build, "finished_now", False):
        queued += [n for n in auto_deploy_build(db, build) if n not in queued]
        db.commit()
    if released or queued:
        out["queued"] = queued
        db.commit()
    return out


@hooks.post("/git")
@hooks.post("/gitea", include_in_schema=False)  # the first address; Gitea webhooks set up before keep working
async def git_hook(request: Request, db: Session = Depends(get_db)):
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413, "payload too large")
    headers = {k.lower(): v for k, v in request.headers.items()}
    sender = githooks.detect(headers)
    if not sender:
        raise HTTPException(400, "unknown sender: expected a Gitea, GitHub or GitLab webhook")
    provider, event = sender
    secret = githooks.load_secret(db)
    if not secret:
        raise HTTPException(503, "Git webhook secret is not configured")
    if not githooks.verify(provider, secret, body, headers):
        raise HTTPException(401, "bad signature" if provider != "gitlab" else "bad token")
    try:
        payload = json.loads(body)
    except ValueError as e:
        raise HTTPException(400, "invalid JSON") from e
    return {"ok": True, "provider": provider, **process(db, provider, event, payload)}


@hooks.post("/env")
async def env_hook(request: Request, db: Session = Depends(get_db)):
    """A project's .env, sent with the uploader's Gitea login; stored as `<repo name>-env` (envhook.py)."""
    body = await request.body()
    if len(body) > envhook.MAX_BODY:
        raise HTTPException(413, ".env 가 너무 커요 (최대 256KB).")
    auth = request.headers.get("authorization", "")
    if not auth:
        raise HTTPException(401, "Gitea 로그인 정보(Authorization 헤더)가 필요해요.")
    base = envhook.gitea_url()
    if not base:
        raise HTTPException(503, "이 Wharfline 에는 WHARFLINE_GITEA_URL 이 설정되지 않았어요.")
    try:
        repo, vars_, text = envhook.parse(json.loads(body))
        s.validate_vars(vars_)
        login = await asyncio.to_thread(envhook.check_push, base, auth, repo)
    except ValueError as e:
        raise HTTPException(400, "JSON 으로 보내 주세요.") from e
    except envhook.Rejected as e:
        raise HTTPException(e.status, e.detail) from e
    return {"ok": True, **envhook.save(db, envhook.env_name(repo), vars_, login, text)}


STATUS_WAIT_MAX = 55  # seconds a status call may hold the line (below common 60 s proxy timeouts)


@hooks.get("/status")
async def status_hook(request: Request, repo: str, sha: str | None = None, branch: str | None = None, wait: int = 0,
                      after: str | None = None):
    """Is my push built and deployed yet? (deploystatus.py) — for anyone whose Git login may push to the repo, on any
    Git server (gitauth.py). `repo` is its full address, and some job must have it as a build repo.

    `sha` picks the commit (a short SHA works), else `branch`'s newest build, else the repo's newest.
    `wait` (seconds, up to 55) holds the answer until the state changes or the wait ends, so a loop needs few calls.
    `after` is the state the caller already knows (empty at first): any other state is answered at once, so a loop
    misses none between two calls. Without it, the wait starts from the state now and a new build step ends it too.
    """
    addr = buildrepos.parse_url(repo)
    if not addr:
        raise HTTPException(400, "repo 는 https://로 시작하는 저장소 주소 전체로 보내 주세요.")
    if sha is not None and not re.fullmatch(r"[0-9a-fA-F]{4,64}", sha.strip()):
        raise HTTPException(400, "sha 는 커밋 해시(앞 4자 이상)로 보내 주세요.")
    auth = request.headers.get("authorization", "")
    if not auth:
        raise HTTPException(401, "Git 로그인 정보(Authorization 헤더)가 필요해요.")

    def allowed() -> bool:
        with SessionLocal() as db:
            url = githooks.registered_address(db, addr[0])
        return url is not None and gitauth.can_push(url, auth)

    try:
        if not await asyncio.to_thread(allowed):
            # The same answer either way: it doesn't tell which repos are registered here.
            raise HTTPException(403, "배포 상태를 볼 수 없어요. 이 저장소 주소가 Wharfline 작업의 빌드 레포에 있는지, "
                                     "git 로그인으로 이 저장소에 push할 수 있는지 확인해 주세요.")
    except gitauth.Unreachable as e:
        raise HTTPException(502, "Git 서버에 로그인을 확인하지 못했어요. Wharfline 서버에서 저장소 주소에 접속할 수 있는지 확인해 주세요.") from e
    repo, host = addr[1], buildrepos.host_of(addr[0])

    def read() -> dict:
        with SessionLocal() as db:
            return deploystatus.commit_status(db, repo, host, sha, branch)

    out = await asyncio.to_thread(read)
    until = time.monotonic() + max(0, min(wait, STATUS_WAIT_MAX))
    while not out["done"] and time.monotonic() < until and (after is None or out["state"] == after):
        await asyncio.sleep(min(3, max(0.05, until - time.monotonic())))
        nxt = await asyncio.to_thread(read)
        changed = (nxt["state"], nxt["build"] and nxt["build"]["step"]) != (out["state"], out["build"] and out["build"]["step"])
        out = nxt
        if changed and after is None:
            break
    return out


# ---------- settings ----------

EVENTS = {
    "gitea": ["workflow_run", "workflow_job", "package"],
    "github": ["workflow_run", "workflow_job", "registry_package"],
    "gitlab": ["Pipeline Hook", "Job Hook"],
}


@router.get("/integrations/git")
def git_settings(db: Session = Depends(get_db)):
    v = s.get_setting(db, githooks.SETTING)
    seen = {p: db.scalar(select(func.max(m.Build.updated_at)).where(m.Build.provider == p)) for p in githooks.PROVIDERS}
    return {"path": "/api/hooks/git", "secretSet": bool(v.get("ciphertext")), "secretCreated": v.get("created"), "events": EVENTS,
            "lastSeen": seen}


@router.post("/integrations/git/secret", dependencies=[Depends(require("resources")), Depends(require_sudo)])
def git_new_secret(db: Session = Depends(get_db)):
    value = githooks.new_secret(db)
    s.log_act(db, "Git 웹훅 비밀값 발급", "이전 비밀값은 더 이상 쓸 수 없어요", "warn")
    db.commit()
    return {"secret": value}


@router.get("/integrations/repos", dependencies=[Depends(require("resources"))])
def list_seen_repos(db: Session = Depends(get_db)):
    """Repo addresses to pick from in the job editor, so nobody has to paste one."""
    return githooks.seen_repos(db)


@router.get("/builds")
def list_builds(db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope)):
    """Builds the viewer's groups allow (all for Owners and groups with every build): every one still running, however
    long ago it was last heard of (so one left 빌드 중 can be ended by hand), then the most recent."""
    q = select(m.Build)
    if scope is not None:
        q = q.where(m.Build.repo.in_(scope))
    running = list(db.scalars(q.where(m.Build.status.in_(("queued", "in_progress"))).order_by(m.Build.updated_at.desc()).limit(50)))
    recent = [b for b in db.scalars(q.order_by(m.Build.updated_at.desc()).limit(30)) if not b.active]
    return [{**b.to_dict(), "repoUrl": repo_url(b), "pushed": [{"image": x["image"], "tag": x["tag"]} for x in b.pushed or []]}
            for b in running + recent]


def repo_url(b: m.Build) -> str | None:
    """The repo's web page: the run's address up to owner/name (…/acme/app/actions/runs/7 → …/acme/app), else its host."""
    if b.url:
        at = b.url.lower().find(f"/{b.repo}")
        end = at + len(b.repo) + 1
        if at > 0 and (end == len(b.url) or b.url[end] in "/?#"):
            return b.url[:end]
    return f"https://{b.host}/{b.repo}" if b.host else None


class BuildEndIn(BaseModel):
    status: Literal["cancelled", "failure"]


BUILD_END_LABEL = {"cancelled": "취소", "failure": "실패"}


@router.post("/builds/{build_id}/end", dependencies=[Depends(require("resources"))])
def end_build(build_id: int, body: BuildEndIn, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope)):
    """End by hand a build left 빌드 중 (its end never came, or came out of order). Nothing deploys: images it pushed
    stay held, as after any build that didn't succeed. If the host reports on it after all, that wins (hand_ended):
    "running" brings back 빌드 중, and its real end deploys as any end does."""
    b = db.get(m.Build, build_id)
    if not b or (scope is not None and b.repo not in scope):
        raise HTTPException(404, "빌드를 찾지 못했어요.")
    if not b.active:
        raise HTTPException(409, "이미 끝난 빌드예요.")
    before = "대기" if b.status == "queued" else "빌드 중"
    b.status, b.step, b.updated_at, b.hand_ended = body.status, None, time.time(), True
    held = sum(1 for x in b.pushed or [] if x.get("held"))
    s.log_act(db, "빌드 상태 변경", f"{b.repo} #{b.run_number or b.run_id} · {before} → {BUILD_END_LABEL[body.status]} (직접 바꿈)"
              + (f" · 올린 이미지 {held}개는 배포하지 않았어요" if held else ""), "warn")
    db.commit()
    return b.to_dict()


# ---------- test event (no real Git host needed) ----------

class TestIn(BaseModel):
    jobId: str
    repo: str  # owner/name of one of the job's build repos
    url: str = ""  # and its address, "" when the row has none
    fail: bool = False
    provider: Literal["gitea", "github", "gitlab"] = "gitea"


def test_tag() -> str:
    """A tag no real build pushes: it shows on the build but never lands on the image or deploys (githooks.is_test_tag)."""
    return f"{githooks.TEST_TAG_PREFIX}{random.getrandbits(24):06x}"


STEPS = ["Set up job", "Checkout", "Login to registry", "Build and push", "Post job"]


def actions_sequence(provider: str, repo: str, host: str, branch: str, tag: str, fail: bool) -> list[tuple[float, str, dict]]:
    """Gitea Actions / GitHub Actions payloads for one build. No image push: _simulate puts the tag on the build itself."""
    run_id = random.randint(10_000, 99_999)
    host = host or ("github.com" if provider == "github" else "gitea.example")
    base = {"repository": {"full_name": repo, "html_url": f"https://{host}/{repo}"}}
    run = {"id": run_id, "run_number": run_id % 1000, "name": "image", "display_title": f"release {tag}",
           "head_branch": branch, "head_sha": f"{random.getrandbits(40):010x}", "html_url": f"https://{host}/{repo}/actions/runs/{run_id % 1000}"}
    seq: list[tuple[float, str, dict]] = [(0, "workflow_run", {**base, "action": "requested", "workflow_run": {**run, "status": "queued"}}),
                                          (1, "workflow_run", {**base, "action": "in_progress", "workflow_run": {**run, "status": "in_progress"}})]
    for i, st in enumerate(STEPS if not fail else STEPS[:4]):
        seq.append((1.6, "workflow_job", {**base, "action": "in_progress", "workflow_job": {
            "run_id": run_id, "name": "build", "status": "in_progress", "steps": [{"name": st, "status": "in_progress", "number": i + 1}]}}))
    seq.append((0.4, "workflow_run", {**base, "action": "completed", "workflow_run": {**run, "status": "completed", "conclusion": "failure" if fail else "success"}}))
    return seq


def gitlab_sequence(repo: str, host: str, branch: str, tag: str, fail: bool) -> list[tuple[float, str, dict]]:
    """GitLab Pipeline Hook / Job Hook payloads for a pipeline of a branch that isn't the default one, so no image tag is recorded."""
    pid = random.randint(100_000, 999_999)
    web = f"https://{host or 'gitlab.example'}/{repo}"
    project = {"path_with_namespace": repo, "web_url": web, "default_branch": ""}

    def pipeline(status: str, running: str | None = None) -> dict:
        return {"object_kind": "pipeline", "project": project, "commit": {"title": f"release {tag}"},
                "object_attributes": {"id": pid, "iid": pid % 1000, "name": "image", "ref": branch, "tag": False,
                                      "sha": f"{random.getrandbits(40):010x}", "status": status, "url": f"{web}/-/pipelines/{pid}"},
                "builds": [{"name": "build-push", "stage": "build", "status": "running" if running else status}]}

    seq: list[tuple[float, str, dict]] = [(0, "Pipeline Hook", pipeline("pending")), (1, "Pipeline Hook", pipeline("running", "build-push"))]
    for st in ["docker info", "docker login", "docker build", "docker push"][: 3 if fail else 4]:
        seq.append((1.6, "Job Hook", {"object_kind": "build", "pipeline_id": pid, "build_name": f"build-push · {st}",
                                      "build_status": "running", "project": project}))
    seq.append((0.8, "Pipeline Hook", pipeline("failed" if fail else "success")))
    return seq


async def _simulate(repo: str, host: str, branch: str, fail: bool, provider: str) -> None:
    """Feeds the same handlers the real webhooks reach, with a realistic sequence of payloads."""
    tag = test_tag()
    seq = gitlab_sequence(repo, host, branch, tag, fail) if provider == "gitlab" else actions_sequence(provider, repo, host, branch, tag, fail)
    for n, (delay, event, payload) in enumerate(seq):
        await asyncio.sleep(delay)
        with SessionLocal() as db:
            out = process(db, provider, event, payload)
            if n == 0 and (b := db.get(m.Build, out["build"])):
                b.tag = tag  # from the start: it never deploys, and a real push can't take this build for its own
                db.commit()


@router.post("/integrations/git/test", dependencies=[Depends(require("resources"))])
async def git_test(body: TestIn, db: Session = Depends(get_db)):
    """시험 빌드: a made-up build of one of a job's build repos. It shows on the jobs and never deploys."""
    job = db.get(m.Job, body.jobId)
    if not job:
        raise HTTPException(404, "작업을 찾을 수 없어요.")
    row = next((r for r in job.build_repos or [] if r["repo"] == body.repo and r["url"] == body.url), None)
    if not row:
        raise HTTPException(400, "이 작업의 빌드 레포가 아니에요.")
    s.log_act(db, "시험 빌드 이벤트", f"{job.name} · {row['repo']} · {githooks.PROVIDER_NAMES[body.provider]} · {'실패' if body.fail else '성공'} 시나리오")
    db.commit()
    asyncio.get_running_loop().create_task(_simulate(row["repo"], buildrepos.host_of(row["url"]), row["branch"] or "main", body.fail, body.provider))
    return {"ok": True, "startedAt": time.time()}
