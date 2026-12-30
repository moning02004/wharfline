"""Git integration: one webhook for Gitea (and Forgejo), GitHub and GitLab.

The sender is told apart by its headers, then each provider's payload is turned
into the same two things Wharfline cares about:

  - build progress : a CI run was queued / is running (and which step) / finished
  - pushed image tag : a new container image tag exists (candidate for auto-deploy)

What each provider sends (pick these events in the webhook settings):

  Gitea/Forgejo  X-Gitea-Event   workflow_run, workflow_job, package     HMAC-SHA256 body signature
  GitHub         X-GitHub-Event  workflow_run, workflow_job, registry_package (or package)
                                                                         HMAC-SHA256 (X-Hub-Signature-256)
  GitLab         X-Gitlab-Event  Pipeline Hook, Job Hook                 X-Gitlab-Token (the secret itself)

GitLab has no "container image pushed" event. A pipeline that succeeds on a Git
tag (image tag = Git tag) or on the default branch (image tag = 8-char short SHA)
counts as a push, which is what the repo's .gitlab-ci.yml does.

Parsing is tolerant: unknown fields are ignored and missing ones fall back to safe defaults.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import buildrepos, crypto
from . import models as m
from . import store as s

log = logging.getLogger("wharfline.githooks")

# The setting kept its first name: the stored secret is encrypted with this context, so renaming it would break decryption.
SETTING = "gitea_webhook"
CONTEXT = "setting:gitea_webhook"
RELEASE_TAG = re.compile(r"^v\d")
DATE_TAG = re.compile(r"^v?\d{4}\.\d{2}\.\d{2}-\d+$")
HOOK_RULES = {"v": "v로 시작", "date": "날짜 (v2026.11.08-1)", "any": "latest 빼고 전부"}


def tag_matches(rule: str, tag: str) -> bool:
    """Does a new tag trigger auto-deploy under a job's rule? (latest is never recorded, so never matches.)"""
    if rule == "any":
        return True
    if rule == "date":
        return bool(DATE_TAG.match(tag))
    if rule.startswith("re:"):
        try:
            return re.fullmatch(rule[3:], tag) is not None
        except re.error:
            return False
    return bool(RELEASE_TAG.match(tag))  # "v", the default
PUSHED = "방금"  # ImageTag.pushed of a tag a Git host told us about; ones someone registered say otherwise
PROVIDERS = ("gitea", "github", "gitlab")
PROVIDER_NAMES = {"gitea": "Gitea", "github": "GitHub", "gitlab": "GitLab"}


# ---------- secret (envelope-encrypted inside the settings table) ----------

def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def secret_envelope(db: Session) -> crypto.Envelope | None:
    v = s.get_setting(db, SETTING)
    if not v.get("ciphertext"):
        return None
    return crypto.Envelope(v["kek_id"], base64.b64decode(v["wrapped_dek"]), base64.b64decode(v["nonce"]), base64.b64decode(v["ciphertext"]))


def set_secret_envelope(db: Session, env: crypto.Envelope) -> None:
    s.set_setting(db, SETTING, kek_id=env.kek_id, wrapped_dek=_b64(env.wrapped_dek), nonce=_b64(env.nonce),
                  ciphertext=_b64(env.ciphertext), created=time.time())


def new_secret(db: Session) -> str:
    value = secrets.token_urlsafe(32)
    set_secret_envelope(db, crypto.encrypt(value.encode(), CONTEXT))
    return value


def load_secret(db: Session) -> str | None:
    env = secret_envelope(db)
    return crypto.decrypt(env, CONTEXT).decode() if env else None


# ---------- who sent it, and is it really them ----------

def detect(headers: dict[str, str]) -> tuple[str, str] | None:
    """(provider, event) from lower-cased request headers, or None if no known provider sent it.

    Gitea also sends X-GitHub-Event for compatibility, so its own header is checked first.
    """
    if headers.get("x-gitea-event"):
        return "gitea", headers["x-gitea-event"]
    if headers.get("x-forgejo-event"):
        return "gitea", headers["x-forgejo-event"]
    if headers.get("x-gitlab-event"):
        return "gitlab", headers["x-gitlab-event"]
    if headers.get("x-github-event"):
        return "github", headers["x-github-event"]
    return None


def verify_signature(secret: str, body: bytes, headers: dict[str, str]) -> bool:
    """Gitea/GitHub sign the raw body with HMAC-SHA256: X-Gitea-Signature (hex) or X-Hub-Signature-256 (sha256=hex)."""
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    given = headers.get("x-gitea-signature") or headers.get("x-forgejo-signature") or headers.get("x-hub-signature-256", "").removeprefix("sha256=")
    return bool(given) and hmac.compare_digest(expected, given.strip().lower())


def verify(provider: str, secret: str, body: bytes, headers: dict[str, str]) -> bool:
    if provider == "gitlab":  # GitLab sends the secret token as-is instead of signing the body
        given = headers.get("x-gitlab-token", "")
        return bool(given) and hmac.compare_digest(secret.encode(), given.encode())
    return verify_signature(secret, body, headers)


# ---------- build progress ----------

def _status(raw: dict) -> str:
    """Gitea/GitHub run or job status → queued | in_progress | success | failure | cancelled | skipped."""
    status = str(raw.get("status") or "").lower()
    if status == "completed":
        conclusion = str(raw.get("conclusion") or "").lower()
        return {"success": "success", "failure": "failure", "cancelled": "cancelled", "skipped": "skipped"}.get(conclusion, "failure")
    if status in ("in_progress", "running"):
        return "in_progress"
    if status in ("success", "failure", "cancelled", "skipped"):  # some Gitea payloads report the final state directly
        return status
    return "queued"  # queued, waiting, requested, pending, blocked


def gitlab_status(status: str) -> str:
    """GitLab pipeline or job status → the same set."""
    status = status.lower()
    if status == "running":
        return "in_progress"
    if status == "success":
        return "success"
    if status == "failed":
        return "failure"
    if status in ("canceled", "canceling", "cancelled"):
        return "cancelled"
    if status == "skipped":
        return "skipped"
    return "queued"  # created, waiting_for_resource, preparing, pending, scheduled, manual


def _repo(payload: dict) -> str:
    return str((payload.get("repository") or {}).get("full_name") or "").lower()


def _gitlab_repo(payload: dict) -> str:
    """group/project (subgroups allowed). Old job payloads only carry the repository home page."""
    path = (payload.get("project") or {}).get("path_with_namespace")
    if not path:
        path = urlparse(str((payload.get("repository") or {}).get("homepage") or "")).path.strip("/")
    return str(path or "").lower()


def _host(payload: dict, *urls: Any) -> str:
    """The Git host an event comes from: its repo's web address, else the build's own."""
    repo, project = payload.get("repository") or {}, payload.get("project") or {}
    found = (buildrepos.host_of(str(u or "")) for u in (repo.get("html_url"), project.get("web_url"), repo.get("homepage"), *urls))
    return next((h for h in found if h), "")[:255]


def _address(payload: dict, repo: str) -> str:
    """The web address an event gives for its repo; "" when it gives none."""
    named, project = payload.get("repository") or {}, payload.get("project") or {}
    found = (buildrepos.parse_url(str(u or "")) for u in (named.get("html_url"), project.get("web_url"), named.get("homepage")))
    return next((x[0] for x in found if x and x[1] == repo), "")


def learn_address(db: Session, repo: str, url: str) -> None:
    """Rows saved without an address get the one an event gives, unless a repo of this name is known on another host."""
    if not url:
        return
    host = buildrepos.host_of(url)
    jobs = list(db.scalars(select(m.Job).where(m.Job.build_repos.contains([{"repo": repo}]))))
    rows = [r for j in jobs for r in j.build_repos if r["repo"] == repo]
    if all(r["url"] for r in rows) or any(buildrepos.host_of(r["url"]) not in ("", host) for r in rows):
        return
    if db.scalar(select(m.Build.id).where(m.Build.repo == repo, m.Build.host.notin_(("", host))).limit(1)):
        return
    for job in jobs:
        mine = [r for r in job.build_repos if r["repo"] == repo]
        if any(not r["url"] for r in mine):
            job.build_repos = [{**r, "url": r["url"] or url} if r["repo"] == repo else r for r in job.build_repos]
            s.log_act(db, "빌드 레포 주소 자동 입력", f"{job.name} ← {url}")


def _stored_build(db: Session, provider: str, repo: str, run_id: int, host: str) -> m.Build | None:
    """The build an event is about. When the event or the stored build has no host, the provider tells hosts apart."""
    q = select(m.Build).where(m.Build.repo == repo, m.Build.run_id == run_id)
    if host and (b := db.scalar(q.where(m.Build.host == host))):
        return b
    q = q.where(m.Build.provider == provider)
    return db.scalar((q.where(m.Build.host == "") if host else q).order_by(m.Build.updated_at.desc()).limit(1))


def _upsert_build(db: Session, provider: str, repo: str, run_id: int, host: str) -> m.Build:
    b = _stored_build(db, provider, repo, run_id, host)
    if b:
        b.host = b.host or host
    else:
        now = time.time()
        b = m.Build(provider=provider, host=host, repo=repo, run_id=run_id, status="queued", started_at=now, updated_at=now)
        db.add(b)
        _warn_other_host(db, b)
    return b


@dataclass
class RunInfo:
    """A CI run as every provider describes it."""

    provider: str
    repo: str
    run_id: int
    status: str
    host: str = ""
    run_number: int | None = None
    workflow: str = ""
    title: str = ""
    branch: str | None = None
    sha: str | None = None
    url: str | None = None
    step: str | None = None
    attempt: int | None = None  # GitHub's run_attempt


def _attempt(provider: str, raw: dict) -> int | None:
    """GitHub's run_attempt. Only GitHub's is trusted: it counts up on every Re-run, so an event of an earlier
    attempt, or a "running" one of an attempt that already ended, is known to be late. Others re-run without it."""
    if provider != "github":
        return None
    try:
        return int(raw["run_attempt"]) if raw.get("run_attempt") is not None else None
    except (TypeError, ValueError):
        return None


def _late(b: m.Build, attempt: int | None, status: str) -> bool:
    """An event that arrived after a newer one: GitHub doesn't deliver webhooks in order, and taking it would turn a
    cancelled or finished build back into 빌드 중 with nothing left to end it."""
    if attempt is None or b.hand_ended:  # an end set by hand was a guess: the host's own word wins
        return False
    now = b.attempt if b.attempt is not None else (1 if b.status not in ("queued", "in_progress") else None)
    if now is None:
        return False
    return attempt < now or (attempt == now and not b.active and status in ("queued", "in_progress"))


def apply_run(db: Session, info: RunInfo) -> m.Build:
    """Store a run's new state and log when it starts or ends. A late event (see _late) changes nothing."""
    b = _upsert_build(db, info.provider, info.repo, info.run_id, info.host)
    if _late(b, info.attempt, info.status):
        b.finished_now = False
        return b
    if info.attempt is not None:
        b.attempt = max(info.attempt, b.attempt or 0)
    # Ended by hand, it hadn't really ended: its real end, when it comes, deploys as any end does.
    was_active = b.active or b.hand_ended
    b.hand_ended = False
    if b.status == "success" and info.status in ("queued", "in_progress"):
        b.tag, b.pushed = None, []  # a rerun after a success starts over; after a failure it still has to deploy what was pushed
    b.run_number = info.run_number or b.run_number
    b.workflow = (info.workflow or b.workflow or "")[:255]
    b.title = (info.title or b.title or "")[:512]
    b.branch = info.branch or b.branch
    b.sha = info.sha or b.sha
    b.url = info.url or b.url
    b.status = info.status
    b.updated_at = time.time()
    # Not stored: set while handling this event, so a job following the repo deploys once per finished build
    # (a redelivered "completed" finds the build already done).
    b.finished_now = was_active and not b.active
    if not b.active:
        b.step = None
    elif info.step:
        b.step = info.step[:255]
    label = f"{info.repo} #{b.run_number or b.run_id}"
    if b.active and not was_active:
        s.log_act(db, "이미지 빌드 시작", f"{label} · {b.branch or '-'}")
    elif not b.active and was_active:
        s.log_act(db, "이미지 빌드 " + ("성공" if b.status == "success" else "종료"), f"{label} · {b.status}",
                  "ok" if b.status == "success" else "bad" if b.status == "failure" else "warn")
    return b


def _warn_other_host(db: Session, b: m.Build) -> None:
    """A job has this repo under another address, and no build ever came from there: the address is likely wrong
    (say, the Git server calls itself by another name). Without this, its builds would just never show up."""
    for job in db.scalars(select(m.Job).where(m.Job.build_repos.contains([{"repo": b.repo}]))):
        rows = [r for r in job.build_repos if r["repo"] == b.repo]
        if not b.host or any(buildrepos.names(r, b.repo, b.host) for r in rows):
            continue
        hosts = {buildrepos.host_of(r["url"]) for r in rows}
        if not db.scalar(select(m.Build.id).where(m.Build.repo == b.repo, m.Build.host.in_(hosts)).limit(1)):
            s.log_act(db, "빌드 레포 주소 확인", f"{job.name} · {b.repo} 빌드가 {b.host}에서 왔는데 작업에는 {', '.join(sorted(hosts))}(으)로 적혀 있어요", "warn")


def _set_step(db: Session, provider: str, repo: str, run_id: int, host: str, step: str | None, url: str | None = None,
              attempt: int | None = None) -> m.Build:
    """A job inside the run started: remember its name as the current step. A late one (see _late) changes nothing."""
    b = _upsert_build(db, provider, repo, run_id, host)
    if _late(b, attempt, "in_progress"):
        return b
    if attempt is not None:
        b.attempt = max(attempt, b.attempt or 0)
    if b.hand_ended:  # it still runs after all
        b.hand_ended = False
        b.status = "in_progress"
    if step:
        b.step = step[:255]
    # A running job means the run is building, even if the run's own "in progress" event hasn't come yet.
    if b.status == "queued" or not b.active:
        b.status = "in_progress"
    b.url = b.url or url
    b.updated_at = time.time()
    return b


def handle_workflow_run(db: Session, payload: dict, provider: str = "gitea") -> m.Build | None:
    run, repo = payload.get("workflow_run") or {}, _repo(payload)
    if not repo or not run.get("id"):
        return None
    learn_address(db, repo, _address(payload, repo))
    return apply_run(db, RunInfo(
        provider=provider, repo=repo, run_id=int(run["id"]), status=_status(run), host=_host(payload, run.get("html_url")), run_number=run.get("run_number"),
        workflow=str(run.get("name") or (payload.get("workflow") or {}).get("name") or ""),
        title=str(run.get("display_title") or (run.get("head_commit") or {}).get("message") or ""),
        branch=run.get("head_branch"), sha=run.get("head_sha"), url=run.get("html_url"), attempt=_attempt(provider, run),
    ))


def handle_workflow_job(db: Session, payload: dict, provider: str = "gitea") -> m.Build | None:
    job, repo = payload.get("workflow_job") or {}, _repo(payload)
    if not repo or not job.get("run_id"):
        return None
    host = _host(payload, job.get("html_url"))
    if _status(job) != "in_progress":
        return _stored_build(db, provider, repo, int(job["run_id"]), host)
    steps = [x for x in job.get("steps") or [] if str(x.get("status")).lower() in ("in_progress", "running")]
    return _set_step(db, provider, repo, int(job["run_id"]), host, str(steps[0].get("name") if steps else job.get("name") or "") or None, job.get("html_url"),
                     _attempt(provider, job))


def handle_gitlab_pipeline(db: Session, payload: dict) -> tuple[m.Build | None, list[tuple[m.Image, str]]]:
    """Pipeline Hook. When it succeeds on a tag or the default branch, the image tag it pushed is recorded too."""
    attrs, repo = payload.get("object_attributes") or {}, _gitlab_repo(payload)
    if not repo or not attrs.get("id"):
        return None, []
    project, commit = payload.get("project") or {}, payload.get("commit") or {}
    running = [j for j in payload.get("builds") or [] if str(j.get("status")).lower() == "running"]
    web = str(project.get("web_url") or "").rstrip("/")
    learn_address(db, repo, _address(payload, repo))
    b = apply_run(db, RunInfo(
        provider="gitlab", repo=repo, run_id=int(attrs["id"]), host=_host(payload, attrs.get("url")), status=gitlab_status(str(attrs.get("status") or "")),
        run_number=attrs.get("iid"), workflow=str(attrs.get("name") or "pipeline"),
        title=str(commit.get("title") or str(commit.get("message") or "").split("\n")[0]),
        branch=attrs.get("ref"), sha=attrs.get("sha"),
        url=attrs.get("url") or (f"{web}/-/pipelines/{attrs['id']}" if web else None),
        step=str(running[0].get("name")) if running else None,
    ))
    if b.status != "success" or not attrs.get("ref"):
        return b, []
    if attrs.get("tag"):
        tag = str(attrs["ref"])
    elif attrs["ref"] == project.get("default_branch") and attrs.get("sha"):
        tag = str(attrs["sha"])[:8]  # CI_COMMIT_SHORT_SHA
    else:
        return b, []  # other branches only check that the image builds
    if tag != "latest" and not b.tag:
        b.tag = tag  # jobs following this repo deploy it even when no image is linked to the repo
    images = {i.ref: i for i in [*images_built_by(db, repo, b.host), *images_for_path(db, repo)]}
    return b, record_tag(db, [i for i in images.values() if not _of_other_host(db, i.ref, repo, b.host)], tag, (repo, b.host))


def handle_gitlab_job(db: Session, payload: dict) -> m.Build | None:
    """Job Hook: only used to show which job is running now."""
    repo = _gitlab_repo(payload)
    if not repo or not payload.get("pipeline_id") or gitlab_status(str(payload.get("build_status") or "")) != "in_progress":
        return None
    return _set_step(db, "gitlab", repo, int(payload["pipeline_id"]), _host(payload), str(payload.get("build_name") or "") or None)


# ---------- pushed image tags ----------

def images_for_path(db: Session, path: str) -> list[m.Image]:
    """Registered images whose ref ends with /<path> on any registry host (owner/name, or group/sub/name on GitLab)."""
    suffix = f"/{path}".lower()
    return [i for i in db.scalars(select(m.Image)) if i.ref.lower().endswith(suffix)]


def jobs_of_repo(db: Session, repo: str, host: str) -> list[m.Job]:
    """Jobs that name the repo on this host as a build repo."""
    jobs = db.scalars(select(m.Job).where(m.Job.build_repos.contains([{"repo": repo}])).order_by(m.Job.ord))
    return [j for j in jobs if any(buildrepos.names(r, repo, host) for r in j.build_repos)]


def registered_address(db: Session, url: str) -> str | None:
    """The address some job registered for this repo, None when there is none. A login is sent there, so https is
    preferred, and an https address never turns into an http one."""
    found = buildrepos.parse_url(url)
    if not found:
        return None
    asked, repo = found
    host = buildrepos.host_of(asked)
    known = sorted({r["url"] for j in jobs_of_repo(db, repo, host) for r in j.build_repos
                    if r["url"] and buildrepos.names(r, repo, host)}, key=lambda u: (not u.startswith("https://"), u))
    return next((u for u in known if u.startswith("https://") or asked.startswith("http://")), None)


def images_built_by(db: Session, repo: str, host: str) -> list[m.Image]:
    """Images some job says this repo builds."""
    refs = {ref for j in jobs_of_repo(db, repo, host) for r in j.build_repos
            if buildrepos.names(r, repo, host) and not r["check"] for ref in r["images"]}
    return list(db.scalars(select(m.Image).where(m.Image.ref.in_(refs)))) if refs else []


def _rows_naming(db: Session, ref: str) -> list[dict[str, Any]]:
    """Every job's build repo rows that name this image."""
    jobs = db.scalars(select(m.Job).where(m.Job.build_repos.contains([{"images": [ref]}])))
    return [r for j in jobs for r in j.build_repos if not r["check"] and ref in r["images"]]


def _repo_building(db: Session, ref: str) -> tuple[str, str] | None:
    """(repo, host) that jobs say builds this image; None when none does, or when they name different ones."""
    repos = {(r["repo"], buildrepos.host_of(r["url"])) for r in _rows_naming(db, ref)}
    return repos.pop() if len(repos) == 1 else None


def known_address(db: Session, ref: str) -> str | None:
    """The address of the one repo jobs say builds this image; None when there is none, or more than one."""
    found = {(r["repo"], buildrepos.host_of(r["url"])): r["url"] for r in _rows_naming(db, ref) if r["url"]}
    return next(iter(found.values())) if len(found) == 1 else None


def link_image(db: Session, ref: str, url: str, settles: bool = False) -> None:
    """Link an image to the repo that builds it in every job that uses the image and has no repo for it yet."""
    for job in db.scalars(select(m.Job).order_by(m.Job.ord)):
        rows = buildrepos.link(job.build_repos, buildrepos.refs_of(job.image, job.extra_images), ref, url, settles)
        if rows is not None:
            job.build_repos = rows
            s.log_act(db, "빌드 레포 자동 연결", f"{job.name} · {ref} ← {url}")


def with_known(db: Session, rows: list[dict[str, Any]], refs: list[str], new: list[str]) -> list[dict[str, Any]]:
    """A job's rows with the repos other jobs have for its `new` images."""
    for ref in new:
        if url := known_address(db, ref):
            rows = buildrepos.link(rows, refs, ref, url, settles=False) or rows
    return rows


def seen_repos(db: Session) -> list[str]:
    """Addresses of the repos jobs use and of those the webhook reported builds of, to pick from."""
    out = {r["url"] for rows in db.scalars(select(m.Job.build_repos)) for r in rows or [] if r["url"]}
    known = {(buildrepos.host_of(u), (buildrepos.parse_url(u) or ("", ""))[1]) for u in out}
    for host, repo, url in db.execute(select(m.Build.host, m.Build.repo, func.max(m.Build.url)).where(m.Build.url.is_not(None))
                                      .group_by(m.Build.host, m.Build.repo)):
        at = url.lower().find(f"/{repo}/")
        if host and at > 0 and (host, repo) not in known and buildrepos.host_of(url) == host:
            out.add(url[:at + 1 + len(repo)])
    return sorted(out, key=str.lower)


def _of_other_host(db: Session, ref: str, repo: str, host: str) -> bool:
    """Jobs say a repo of this name builds the image, but only one on another host: this push isn't the image's."""
    rows = [r for r in _rows_naming(db, ref) if r["repo"] == repo]
    return bool(host and rows) and not any(buildrepos.names(r, repo, host) for r in rows)


def images_for_package(db: Session, owner: str, name: str) -> list[m.Image]:
    return images_for_path(db, f"{owner}/{name}")


TEST_TAG_PREFIX = "wharfline-test-"  # tags of 시험 빌드: shown on the build, never stored on images or deployed


def is_test_tag(tag: str | None) -> bool:
    return bool(tag) and str(tag).startswith(TEST_TAG_PREFIX)


def _tag_build(db: Session, repo: str, host: str, tag: str) -> m.Build | None:
    """The build that pushed this tag: one that has the tag already (a build may push several images), else one
    running now (its first tag is noted on it), else the last to succeed. Never a 시험 빌드. None when there is none."""
    recent = list(db.scalars(_of_repo(repo, host).where(
        m.Build.updated_at > time.time() - 3600).order_by(m.Build.updated_at.desc(), m.Build.id.desc())))
    real = [b for b in recent if is_test_tag(tag) or not is_test_tag(b.tag)]
    running = [b for b in real if b.active]
    b = next((x for x in real if x.tag == tag), None) or next((x for x in running if not x.tag), None) \
        or next(iter(running), None) or next((x for x in real if x.status == "success" and not x.tag), None)
    if b and not b.tag:
        b.tag = tag
    return b


def record_tag(db: Session, images: list[m.Image], tag: str, source: tuple[str, str] | None = None) -> list[tuple[m.Image, str]]:
    """Add a pushed tag to each image. Returns (image, tag) pairs that are new release tags (candidates for auto-deploy).

    `source`: (repo, host) the event named; without it, the one the jobs say builds the image.
    A test build tag (wharfline-test-…) only shows on its build: the registry has no such image.
    """
    released: list[tuple[m.Image, str]] = []
    if tag == "latest":  # a moving pointer, not a version: the newest known tag already plays this role
        return released
    if is_test_tag(tag):
        for built_by in {r for i in images if (r := source or _repo_building(db, i.ref))}:
            _tag_build(db, *built_by, tag)
        return released
    for img in images:
        if any(t.name == tag for t in img.tags):
            continue
        img.tags.append(m.ImageTag(name=tag, digest="", pushed=PUSHED, pushed_at=time.time()))
        s.log_act(db, "새 이미지 태그", f"{img.ref}:{tag}")
        # The repo the event names, else (it has no build, say the package sits in another repo) the one jobs name.
        sources = [x for x in dict.fromkeys((source, _repo_building(db, img.ref))) if x]
        if b := next((found for x in sources if (found := _tag_build(db, *x, tag))), None):
            b.pushed = [*(b.pushed or []), {"image": img.ref, "tag": tag, "held": b.reports_end and b.status != "success"}]
        released.append((img, tag))  # each job's auto-deploy rule decides which of these deploy
    return released


def pushed_by(db: Session, ref: str, tag: str) -> tuple[m.Build | None, bool]:
    """(the build that pushed this tag of an image, whether its deploy waits for that build)"""
    b = db.scalar(select(m.Build).where(m.Build.pushed.contains([{"image": ref, "tag": tag}])).order_by(m.Build.updated_at.desc()).limit(1))
    return b, bool(b) and any(x["held"] for x in b.pushed if (x["image"], x["tag"]) == (ref, tag))


def package_push(payload: dict) -> tuple[str, str, str] | None:
    """(owner, name, tag) of a pushed container image, from Gitea's `package` or GitHub's `registry_package`/`package` event."""
    pkg = payload.get("package") or payload.get("registry_package") or {}
    # GitHub: "published" for a new image, "updated" when a tag goes on an image it already has. An unchanged build
    # (all layers from cache) comes out with the same digest, so its new tag arrives only as "updated".
    if str(payload.get("action")) not in ("created", "published", "updated"):
        return None
    if str(pkg.get("type") or pkg.get("package_type") or "container").lower() != "container":
        return None
    owner = str((pkg.get("owner") or {}).get("login") or "").lower()
    version = pkg.get("package_version") or {}
    tag = ((version.get("container_metadata") or {}).get("tag") or {}).get("name")  # GitHub: the tag, version is a digest
    tag = str(tag or (pkg.get("version") if isinstance(pkg.get("version"), str) else "") or version.get("version") or "")
    name = str(pkg.get("name") or "").lower()
    if not owner or not name or not tag or tag.startswith("sha256:"):  # digest-only pushes carry no tag
        return None
    return owner, name, tag


def handle_package(db: Session, payload: dict) -> list[tuple[m.Image, str]]:
    pushed = package_push(payload)
    if not pushed:
        return []
    owner, name, tag = pushed
    images = images_for_package(db, owner, name)
    # The event may say which Git repo the package belongs to.
    pkg = payload.get("package") or payload.get("registry_package") or {}
    named = payload.get("repository") or pkg.get("repository") or {}
    repo, host = str(named.get("full_name") or "").lower(), _host({"repository": named})
    if not repo:
        return record_tag(db, images, tag)
    url = _address({"repository": named}, repo)
    learn_address(db, repo, url)
    # Images are matched by path, so one of the same name in another registry would match too: link only the
    # one in the Git server's own registry, or the only one there is.
    own = [i for i in images if host and i.ref.split("/")[0] == host] or images
    if url and len(own) == 1:
        link_image(db, own[0].ref, url, settles=tag != "latest" and not is_test_tag(tag))
    if tag != "latest":
        _tag_build(db, repo, host, tag)  # the build of that repo running now pushed it, registered image or not
    return record_tag(db, [i for i in images if not _of_other_host(db, i.ref, repo, host)], tag, (repo, host))


# ---------- reading builds ----------

def _of_repo(repo: str, host: str, branch: str | None = None):
    """Builds of a repo on one host. Without a host (a row with no address, an event that doesn't tell) on any."""
    q = select(m.Build).where(m.Build.repo == repo)
    if host:
        q = q.where(m.Build.host == host)
    return q.where(m.Build.branch == branch) if branch else q


def current_repo_build(db: Session, row: dict[str, Any], scope: set[str] | None = None,
                       memo: dict | None = None) -> dict[str, Any] | None:
    """The build of a build repo row that matters now: the newest started of those running (with `activeCount`, how many run),
    else the newest started of all. An older build finishing while a newer one runs doesn't take its place.

    `scope` limits which build repos may be shown (None = all). `memo`: answers kept while one list is made, where
    several jobs often follow the same repo.
    """
    if not s.repo_allowed(scope, row["repo"]):
        return None
    key = (row["repo"], buildrepos.host_of(row["url"]), row["branch"])
    if memo is not None and key in memo:
        return memo[key]
    of_repo = _of_repo(*key)
    running = db.scalars(of_repo.where(m.Build.status.in_(("queued", "in_progress"))).order_by(m.Build.started_at.desc(), m.Build.id.desc())).all()
    if running:
        found = running[0].to_dict() | {"activeCount": len(running)}
    else:
        b = db.scalar(of_repo.order_by(m.Build.started_at.desc(), m.Build.id.desc()).limit(1))
        found = b.to_dict() | {"activeCount": 0} if b else None
    if memo is not None:
        memo[key] = found
    return found


def current_build(db: Session, rows: list[dict[str, Any]], scope: set[str] | None = None,
                  memo: dict | None = None) -> dict[str, Any] | None:
    """current_repo_build over several build repo rows: a running one first, then the newest started."""
    found = [b for r in rows if (b := current_repo_build(db, r, scope, memo))]
    return max(found, key=lambda b: (b["active"], b["startedAt"], b["id"]), default=None)


def worth_showing(b: dict[str, Any] | None) -> dict[str, Any] | None:
    """A build worth showing next to a job: running now, succeeded in the last 15 minutes, or failed in the last day."""
    if not b:
        return None
    age = time.time() - b["updatedAt"]
    if b["active"] or (b["status"] == "success" and age < 900) or (b["status"] == "failure" and age < 86400):
        return b
    return None


def job_build(db: Session, job: m.Job, scope: set[str] | None = None, memo: dict | None = None) -> dict[str, Any] | None:
    """The build of the job's main image. Rows that name no image (no version to pick, or 확인 필요) count here too,
    and so does every row of a job without images."""
    refs = buildrepos.refs_of(job.image, job.extra_images)
    return current_build(db, [r for r in job.build_repos or [] if not r["images"] or job.image in r["images"] or not refs], scope, memo)


def image_build(db: Session, job: m.Job, ref: str, scope: set[str] | None = None, memo: dict | None = None) -> dict[str, Any] | None:
    """The build of one of the job's images, by the rows that name it."""
    return current_build(db, [r for r in job.build_repos or [] if ref in r["images"]], scope, memo)


def repo_builds(db: Session, row: dict[str, Any], limit: int = 5, scope: set[str] | None = None) -> list[dict[str, Any]]:
    """Recent builds of a build repo row, newest first."""
    if not s.repo_allowed(scope, row["repo"]):
        return []
    of_repo = _of_repo(row["repo"], buildrepos.host_of(row["url"]), row["branch"])
    return [b.to_dict() for b in db.scalars(of_repo.order_by(m.Build.updated_at.desc()).limit(limit))]


def image_builds(db: Session, job: m.Job, ref: str, limit: int = 5, scope: set[str] | None = None) -> list[dict[str, Any]]:
    """Recent builds of one of the job's images, newest first."""
    found = {b["id"]: b for r in buildrepos.rows_for(job.build_repos, ref) for b in repo_builds(db, r, limit, scope)}
    return sorted(found.values(), key=lambda b: b["updatedAt"], reverse=True)[:limit]


def build_for_tag(db: Session, rows: list[dict[str, Any]] | None, ref: str, tag: str, scope: set[str] | None = None) -> m.Build | None:
    """The CI run that pushed this tag of a job's image (`rows`: the job's build repos), if the Git host told us about it."""
    repos = {(r["repo"], buildrepos.host_of(r["url"])) for r in buildrepos.rows_for(rows, ref) if s.repo_allowed(scope, r["repo"])}
    if not repos:
        return None
    from_any = or_(*((m.Build.repo == repo) & (m.Build.host == host) if host else m.Build.repo == repo for repo, host in repos))
    return db.scalar(select(m.Build).where(from_any, m.Build.tag == tag).order_by(m.Build.updated_at.desc()).limit(1))


def build_repos(db: Session) -> list[str]:
    """Every build repo Wharfline knows about: named by a job, or seen in a build event."""
    named = {r["repo"] for rows in db.scalars(select(m.Job.build_repos)) for r in rows or []}
    return sorted(named | set(db.scalars(select(m.Build.repo).distinct())))


def build_line(b: m.Build) -> str:
    ref = f"{b.branch or '-'}@{(b.sha or '')[:7]}" if b.sha else (b.branch or "-")
    host = PROVIDER_NAMES.get(b.provider, b.provider)
    return f"빌드({host}): {b.repo} #{b.run_number or b.run_id} · {ref} · {'성공' if b.status == 'success' else b.status} → {b.tag}"
