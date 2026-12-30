import asyncio
import base64
import binascii
import json
import re
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Literal
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .. import buildrepos
from .. import bundles
from .. import composestate
from .. import composeup
from .. import deployers
from .. import deploystatus
from .. import events
from .. import executor
from .. import githooks
from .. import jobsites
from .. import models as m
from .. import playinspect
from .. import preflight
from .. import repofiles
from .. import repodetect
from .. import runner
from .. import store as s
from .. import verify as verifier
from ..agenthub import HUB, AgentError
from ..ai import advice
from ..db import get_db
from ..deps import build_scope, require, require_login, require_sudo, viewer
from ..ops import act, failure
from ..ops import events as ops_events
from . import ops as ops_routes
from .envs import plain_text, replace_vars, vars_from

router = APIRouter(prefix="/api", tags=["deploy"], dependencies=[Depends(require_login)])


class ViewRows:
    """What job_view reads for many jobs, read once: their inventories with servers, their images with tags, member
    names and secret variable names. Without it a list asks the database the same things again for every job."""

    def __init__(self, db: Session, jobs: list[m.Job], names: dict[str, str] | None = None):
        inv_names = {j.inventory for j in jobs}
        refs = {j.image for j in jobs if j.image} | {x["ref"] for j in jobs for x in j.extra_images or []}
        invs = db.scalars(select(m.Inventory).where(m.Inventory.name.in_(inv_names)).options(selectinload(m.Inventory.hosts))) if inv_names else []
        self.inventories = {i.name: i.to_dict() for i in invs}
        # Tags as plain rows: CI leaves thousands, and making each an ORM object took most of a list's time.
        self.images = {ref: {"ref": ref, "registry": reg, "tags": []}
                       for ref, reg in db.execute(select(m.Image.ref, m.Image.registry_id).where(m.Image.ref.in_(refs)))} if refs else {}
        if refs:
            q = (select(m.ImageTag.image_ref, m.ImageTag.name, m.ImageTag.digest, m.ImageTag.pushed)
                 .where(m.ImageTag.image_ref.in_(refs)).order_by(m.ImageTag.pushed_at.desc()))
            for ref, name, digest, pushed in db.execute(q):
                self.images[ref]["tags"].append({"name": name, "digest": digest, "pushed": pushed})
        self.names = member_names(db) if names is None else names
        ids = [j.id for j in jobs]
        self.secret_names = {x.job_id: list(x.var_names) for x in db.scalars(select(m.JobSecretVars).where(m.JobSecretVars.job_id.in_(ids)))} if ids else {}
        self.last_ok = s.last_ok_tags(db, [j.id for j in jobs if j.image])
        self.last_runs = s.last_run_nos(db, [j.id for j in jobs])  # the list's 최근 실행 log and 승인 buttons
        self.builds: dict = {}  # githooks.current_repo_build answers, by build repo
        self._runs: dict = {}  # deploystatus.with_deploy_stage's runs, by (build, job)

    def stage(self, db: Session, job: m.Job, build: dict | None, tag_now: str | None) -> dict | None:
        return deploystatus.with_deploy_stage(db, job, build, tag_now, self._runs)

    def image(self, ref: str | None) -> dict:
        return (self.images.get(ref) if ref else None) or {"ref": ref, "tags": [], "registry": None}


# A job in a list carries its images' newest tags only (plus the ones it runs or would go back to): CI pushes a tag for
# every build and Wharfline keeps them all, so the full lists grew the job list to megabytes. The deploy dialog lets
# you type any other tag.
LIST_TAGS = 30


def few_tags(tags: list, keep: set) -> list:
    """The newest LIST_TAGS of `tags` (dicts with "name", or names), and any of `keep` further down."""
    name = (lambda t: t["name"]) if tags and isinstance(tags[0], dict) else (lambda t: t)
    return tags[:LIST_TAGS] + [t for t in tags[LIST_TAGS:] if name(t) in keep]


def job_view(db: Session, job: m.Job, scope: set[str] | None, who: m.Member | None, rows: ViewRows | None = None) -> dict:
    """`who` is the viewer (an Owner's X-View-As preview included); `canEdit` is shown for them. `rows`: read ahead for
    a list (one job's view reads its own)."""
    rows = rows or ViewRows(db, [job])
    j = job.to_dict()
    img = rows.image(j["image"])
    has_image = bool(j["image"])
    to = deployers.of(j)
    prev = s.prev_tag(db, j, img, rows.last_ok.get(job.id))
    return {
        **j,
        "last": {**j["last"], "no": rows.last_runs.get(job.id)},
        **(to.view_of(rows.inventories.get(j["inventory"]), j) if to is deployers.SERVERS else to.view(db, j)),  # servers: read ahead
        "imageTags": few_tags(img["tags"], {j["tagNow"], prev}),
        "latestTag": img["tags"][0]["name"] if img["tags"] else None,
        "prevTag": prev,
        "build": rows.stage(db, job, githooks.worth_showing(githooks.job_build(db, job, scope, rows.builds)), job.tag_now),
        "extraImages": [extra_view(db, job, x, scope, rows) for x in job.extra_images or []],
        # The services of the job's files that run each image, by "<ref>|<variable>", to name the versions with.
        "imageServices": image_services_of(job),
        "canEdit": s.can_edit(who, job),
        # Who made the job: their name, or the email when the account is gone; None for jobs made before this was kept.
        "createdByName": rows.names.get(job.created_by, job.created_by) if job.created_by else None,
        # Playbook variables: plain ones with values, secret ones by name only (values never leave the server).
        "playVars": [list(x) for x in job.play_vars or []],
        "secretVarNames": rows.secret_names.get(job.id, []),
    }


def extra_view(db: Session, job: m.Job, x: dict, scope: set[str] | None = None, rows: ViewRows | None = None) -> dict:
    """An extra watched image with the tags Wharfline knows (newest first) and its CI build worth showing."""
    rows = rows or ViewRows(db, [job])
    tags = [t["name"] for t in rows.image(x["ref"])["tags"]]
    return {**x, "tags": few_tags(tags, {x.get("tagNow"), x.get("defaultTag")}), "latestTag": tags[0] if tags else None,
            "build": rows.stage(db, job, githooks.worth_showing(githooks.image_build(db, job, x["ref"], scope, rows.builds)), x.get("tagNow"))}


def job_views(db: Session, jobs: list[m.Job], scope: set[str] | None, who: m.Member | None,
              names: dict[str, str] | None = None) -> list[dict]:
    rows = ViewRows(db, jobs, names)
    return [job_view(db, j, scope, who, rows) for j in jobs]


def member_names(db: Session) -> dict[str, str]:
    return {x.email: x.name for x in db.scalars(select(m.Member))}


def run_view(rec: m.Run, names: dict[str, str]) -> dict:
    """A run with the names of who asked for and decided an approval."""
    d = rec.to_dict()
    d["requestedByName"] = names.get(rec.requested_by or "", rec.requested_by)
    d["decidedByName"] = names.get(rec.decided_by or "", rec.decided_by)
    return d


def all_jobs(db: Session, who: m.Member | None) -> list[m.Job]:
    """The jobs `who` may see (store.can_see_job), in list order."""
    jobs = select(m.Job).order_by(m.Job.ord).options(selectinload(m.Job.playbook_repo))
    return [j for j in db.scalars(jobs) if s.can_see_job(who, j)]


NO_JOB = "작업을 찾을 수 없어요."
NO_RUN = "실행 기록을 찾을 수 없어요."


def seen_job(db: Session, job_id: str, who: m.Member | None) -> m.Job:
    """The job, or 404 when it is missing or hidden from `who`: a hidden job looks the same as a missing one."""
    job = db.get(m.Job, job_id)
    if not job or not s.can_see_job(who, job):
        raise HTTPException(404, NO_JOB)
    return job


def runs_query(db: Session, who: m.Member | None):
    """select(Run) limited to runs of jobs `who` may see."""
    ids = s.visible_job_ids(db, who)
    q = select(m.Run)
    return q if ids is None else q.where(m.Run.job_id.in_(ids))


def seen_run(db: Session, no: int, who: m.Member | None) -> m.Run:
    """The run, or 404 when it is missing or belongs to a job hidden from `who` (or a deleted job, for non-Admins)."""
    rec = db.get(m.Run, no)
    ids = s.visible_job_ids(db, who) if rec else set()
    if not rec or (ids is not None and rec.job_id not in ids):
        raise HTTPException(404, NO_RUN)
    return rec


ALERT_LIMIT = 8  # the dashboard's 알림 card shows this many, then "+N"
FAILED_DAYS = 7  # failed deploys older than this drop off the card


def ago(ts: float) -> str:
    sec = max(0, time.time() - ts)
    if sec < 60:
        return "방금"
    if sec < 3600:
        return f"{int(sec // 60)}분 전"
    if sec < 86400:
        return f"{int(sec // 3600)}시간 전"
    return f"{int(sec // 86400)}일 전"


def problem_alerts(db: Session, who: m.Member | None, shown: set[str]) -> list[dict]:
    """The open problems (app/ops) the lines above don't tell already. `shown`: "run:<no>" and "host:<id>" with a line of their own."""
    out = []
    for e in ops_routes.open_events(db, who):
        if e.kind in ("deploy.failed", "deploy.interrupted") or (e.run_no and f"run:{e.run_no}" in shown) or (e.host_id and f"host:{e.host_id}" in shown):
            continue
        told = db.scalar(select(m.OpsAction.id).where(m.OpsAction.event_id == e.id, m.OpsAction.action == "notify", m.OpsAction.state == "ok").limit(1))
        out.append({"kind": e.kind, "tone": "bad" if e.severity == "bad" else "warn", "title": e.title, "hostId": e.host_id, "eventId": e.id,
                    "sub": " · ".join(x for x in ((e.detail or {}).get("text", ""), "알림 보냄" if told else "") if x), **advice.short(db, e, who),
                    **({"run": e.run_no} if e.run_no else {"to": f"/jobs/{e.job_id}" if e.job_id else "/clusters" if e.kind == "cluster.offline" else "/inventory" if e.host_id or e.kind == "system.network" else "/notify"})})
    return out


def dashboard_alerts(db: Session, who: m.Member | None, hosts: list[m.Host], names: dict[str, str],
                     jobs: list[m.Job] | None = None, pending: list[m.Run] | None = None) -> list[dict]:
    """What the viewer should look at now, most serious first.

    Each: {kind, tone, title, sub, to (route) or run (run no to open)}. Only things the viewer can see:
    deploys need the jobs or runs menu, servers the inventory menu, approvals the approve permission.
    """
    menus = s.visible_menus(who)
    sees = lambda menu: menus is None or menu in menus  # noqa: E731
    out: list[dict] = []

    if sees("inventory"):
        for h in hosts:
            if h.host_key == "changed":
                out.append({"kind": "hostKey", "tone": "bad", "title": f"{h.name} 호스트 키가 바뀌었어요",
                            "sub": f"{h.inventory.name} · {h.ip} · 확인 전까지 배포가 막혀요", "to": "/inventory", "hostId": h.id})

    # `pending`: the runs waiting for approval, already read by the dashboard (those who may approve see every job's)
    waiting = db.scalars(select(m.Run).where(m.Run.status == "approval").order_by(m.Run.no)) if pending is None else pending
    approvals = {r.no: r for r in waiting} if s.can(who, "approve") else {}
    ready = {r.job_id: r for r in approvals.values() if r.origin == "rollback"}  # going back only waits for a yes
    if sees("jobs") or sees("runs"):
        job_ids = {j.id for j in (all_jobs(db, who) if jobs is None else jobs)}
        cutoff = time.time() - FAILED_DAYS * 86400
        seen: set[str] = set()
        # Each job's latest run only (DISTINCT ON), newest first: not every run of the last days.
        latest = (select(m.Run).where(m.Run.job_id.in_(job_ids), m.Run.started_at >= cutoff, m.Run.status.notin_(("approval", "rejected", "queued")))
                  .order_by(m.Run.job_id, m.Run.no.desc()).distinct(m.Run.job_id))
        recent = sorted(db.scalars(latest), key=lambda r: r.no, reverse=True) if job_ids else []
        for r in recent:
            if r.job_id in seen or r.job_id not in job_ids:
                continue
            seen.add(r.job_id)  # only each job's latest run counts: a later success clears the failure
            if r.status == "bad":
                tags = [r.tag] if r.tag and r.tag != "-" else []
                tags += [f"{k} {v}" for k, v in (r.extra_tags or {}).items()]
                why = failure.label(r.failure)
                if back := ready.get(r.job_id):
                    approvals.pop(back.no)
                    out.append({"kind": "approval", "tone": "bad", "title": f"{r.job} 배포 실패", "run": back.no,
                                "sub": " · ".join([*tags, ago(r.started_at or 0), f"{act.version(back)}{act.josa(act.version(back), '으로', '로')} 되돌릴 준비가 됐어요"])})
                    continue
                out.append({"kind": "failed", "tone": "bad", "title": f"{r.job} 배포 실패",
                            "sub": " · ".join(x for x in [f"#{r.no}", *tags, ago(r.started_at or 0), why] if x), "run": r.no,
                            **advice.short(db, advice.of_run(db, r.no), who)})

    if approvals:
        for r in approvals.values():
            asker = names.get(r.requested_by or "", r.requested_by) or r.by
            out.append({"kind": "approval", "tone": "warn", "title": f"{r.job} 승인 대기",
                        "sub": " · ".join(x for x in (f"#{r.no}", f"{asker}님 요청", r.tag if r.tag != "-" else "", composeup.text(r.up_mode, r.down_services) if r.up_mode in ("some", "down") else "") if x), "run": r.no})

    if sees("inventory"):
        off: dict[str, list[m.Host]] = {}
        for h in hosts:
            if h.status == "off" and h.host_key != "changed":  # a changed key is already listed above
                off.setdefault(h.inventory.name, []).append(h)
        for inv, hs in off.items():
            if len(hs) == 1:
                title, sub = f"{hs[0].name} 응답 없음", f"{inv} · {hs[0].ip} · 배포에서 빠져요"
            else:
                title, sub = f"{inv} 서버 {len(hs)}대 응답 없음", f"{', '.join(h.name for h in hs)} · 배포에서 빠져요"
            out.append({"kind": "offline", "tone": "warn", "title": title, "sub": sub, "to": "/inventory"})

    shown = {f"run:{a['run']}" for a in out if a.get("run")} | {f"host:{a['hostId']}" for a in out if a.get("hostId")}
    problems = problem_alerts(db, who, shown | {f"host:{h.id}" for h in hosts if h.status == "off"})
    out = [a for a in out if a["tone"] == "bad"] + problems + [a for a in out if a["tone"] != "bad"]

    if s.can(who, "admin"):  # the Owner can require 2FA for everyone (보안 설정)
        total, missing = db.execute(select(func.count(), func.count().filter(m.Member.tfa.is_(False))).select_from(m.Member)).one()
        if missing:
            out.append({"kind": "tfa", "tone": "neutral", "title": f"2단계 인증 안 쓴 멤버 {missing}명",
                        "sub": f"멤버 {total}명 중 {total - missing}명 사용 중", "to": "/security"})
    return out


@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    scope = s.build_scope(who)
    hosts = list(db.scalars(select(m.Host).order_by(m.Host.id)))
    online = sum(1 for h in hosts if h.status == "on")
    names = member_names(db)
    jobs = all_jobs(db, who)
    pending = list(db.scalars(runs_query(db, who).where(m.Run.status == "approval").order_by(m.Run.no)))
    alerts = dashboard_alerts(db, who, hosts, names, jobs, pending)
    return {
        "me": s.me_dict(who) if who else None,
        "stats": {
            "today": 7, "todayOk": 6, "todayBad": 1,
            "successRate": "96.4%", "successDelta": "+2.1%p",
            "hostsOnline": online, "hostsTotal": len(hosts),
            "avgDuration": "1m 31s",
        },
        "alerts": alerts[:ALERT_LIMIT],
        "alertsMore": max(0, len(alerts) - ALERT_LIMIT),
        "recentRuns": [run_view(r, names) for r in db.scalars(runs_query(db, who).order_by(m.Run.no.desc()).limit(5))],
        "pendingApprovals": [run_view(r, names) for r in pending],
        "jobs": job_views(db, jobs, scope, who, names),
    }


@router.get("/nav/counts")
def nav_counts(db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The numbers beside the menus (배포 작업, 인벤토리 servers, 키), counted in the database: every page change asks."""
    ids = s.visible_job_ids(db, who)
    jobs = db.scalar(select(func.count()).select_from(m.Job)) if ids is None else len(ids)
    return {"jobs": jobs, "inventory": db.scalar(select(func.count()).select_from(m.Host)),
            "keys": db.scalar(select(func.count()).select_from(m.Key))}


@router.get("/jobs")
def list_jobs(db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
              who: m.Member | None = Depends(viewer)):
    """Only the jobs the viewer may see (store.can_see_job)."""
    return job_views(db, all_jobs(db, who), scope, who)


class PlaybookIn(BaseModel):
    # upload: a playbook uploaded with its files (JobIn.files); path is the playbook among them
    source: str = Field(pattern="^(git|builtin|script|upload)$")
    url: str = ""
    branch: str = "main"
    path: str = ""
    key: str = ""


class ComposeIn(BaseModel):
    """A Docker Compose app. url: where its compose file lives; empty when the file was pasted in."""
    url: str = ""
    branch: str = "main"
    path: str = ""
    key: str = ""


class RepoSourceIn(BaseModel):
    """Where a file + script job's files come from at each deploy: a compose file's folder in a Git repo. url "": none."""
    url: str = ""
    branch: str = "main"
    path: str = ""
    key: str = ""


class EditorsIn(BaseModel):
    groups: list[str] = []  # group ids
    members: list[str] = []  # member emails


class ScriptStep(BaseModel):
    """One step of an SSH script: a name for the log, and shell commands run on every target server."""
    name: str
    run: str


class FileIn(BaseModel):
    path: str
    content: str


class LinkIn(BaseModel):
    name: str = ""
    url: str


class SiteIn(BaseModel):
    domain: str
    target: str


class ExtraImageIn(BaseModel):
    """A watched image besides the main one. VAR becomes $VAR_IMAGE, $VAR_TAG and $VAR_IMAGE_REF."""
    image: str
    var: str


class BuildRepoIn(BaseModel):
    """A Git repo whose CI builds images of the job (app/buildrepos.py)."""
    url: str  # https://host/owner/name; a saved row without an address may send its owner/name back
    branch: str = ""  # only builds of this branch; empty: any
    images: list[str] = []  # refs of the job's images it builds; may be empty when the job has one image, or none with a version
    on: Literal["build", "tag"] = "build"  # see app/buildrepos.py


class JobIn(BaseModel):
    name: str
    playbook: PlaybookIn
    script: list[ScriptStep] = []  # used when playbook.source == "script"
    servicePath: str = ""  # SSH script jobs: folder on the servers; default /srv/<job slug>
    files: list[FileIn] | None = None  # SSH script jobs: uploaded to SERVICE_PATH; None keeps the current files on edit
    extraImages: list[ExtraImageIn] = []
    inventory: str
    targets: list[str] = []
    image: str = ""
    envMode: str = Field(default="paste", pattern="^(paste|existing|none|copy)$")  # copy: a new set with envName's values
    envName: str | None = None
    envVars: list[list[str]] = []
    envText: str | None = None  # the pasted .env as written; when sent, envVars come from it and its comments are kept
    editors: EditorsIn = Field(default_factory=EditorsIn)
    hook: bool = False
    hookRule: str = "v"  # v | date | any | re:<regex>
    autoDelay: int | None = None  # seconds an auto-deploy waits for more of the release; None: the server's default
    protected: bool = True
    lock: bool = True
    rollback: bool = True
    # Git playbook jobs only (playbook.source == "git"):
    playVars: list[list[str]] = []  # plain playbook variables [[name, value], ...]
    secretVars: list[list[str]] | None = None  # secret ones; None: none on create, keep the saved ones on edit
    copySecretVarsFrom: str | None = None  # create only (복제): copy the secret variables of this job id
    # Secret names whose saved value stays (edit: this job's, 복제: copySecretVarsFrom's) while secretVars
    # brings new values for others. The form never has the saved values, so it can change one without the rest.
    keepSecretVars: list[str] = []
    compose: ComposeIn | None = None  # a Docker Compose app: Wharfline writes the script (playbook.source must be "script")
    runUser: str = ""  # the server account the job runs as on each server; empty: the inventory's account
    buildRepos: list[BuildRepoIn] | None = None  # None: none on create, keep the saved ones on edit
    repoSource: RepoSourceIn | None = None  # file + script jobs; None: none on create, keep it on edit
    detectChanges: bool | None = None  # ask before deploying repo files that changed; None: off on create, keep on edit
    tagPerImage: bool | None = None  # one variable read by different images: a version each. None: on for new jobs, keep on edit
    links: list[LinkIn] | None = None  # web links of the deployed service. None: none on create, keep the saved ones on edit
    sites: list[SiteIn] | None = None  # 도메인 (app/jobsites.py). None: none on create, keep the saved ones on edit
    verify: verifier.VerifyIn | None = None  # 배포 후 확인 (app/verify.py). None: off on create, keep it on edit
    # Jobs that run docker compose (app/composeup.py, app/composestate.py). None: the default on create, keep it on edit.
    upMode: Literal["replace", "some", "down"] | None = None  # 배포 방식: replace what changed, or take some or everything down first
    downServices: list[str] | None = None  # the ones "some" takes down
    autoServices: list[str] | None = None  # 자동 배포할 서비스: auto deploys start only these; [] or every one: all. None: keep on edit
    watch: int | None = None  # 올린 뒤 지켜보기 in seconds; 0: off


class JobUpdate(JobIn):
    envMode: str = Field(default="keep", pattern="^(keep|paste|existing|none)$")  # keep: leave the .env as it is


BAD_PATH = "플레이북 경로는 레포 안의 .yml 파일이에요. 예: deploy/app.yml"
RUN_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")


MAX_AUTO_DELAY = 600


def check_auto_delay(seconds: int | None) -> int | None:
    """빌드 완료 대기 시간: 0..600 seconds, or None for the server's default."""
    if seconds is None:
        return None
    if not 0 <= seconds <= MAX_AUTO_DELAY:
        raise HTTPException(400, f"빌드 완료 대기 시간은 0초에서 {MAX_AUTO_DELAY}초 사이로 적어 주세요.")
    return seconds


def check_run_user(text: str) -> str | None:
    """The job's server account, or None for the inventory's. root never: agents refuse it."""
    user = (text or "").strip()
    if not user:
        return None
    if user == "root" or not RUN_USER_RE.match(user):
        raise HTTPException(400, "실행 계정은 deploy, ubuntu처럼 영문 소문자로 적어 주세요 (root는 안 돼요).")
    return user
def check_up(body: JobIn, script: list[dict[str, str]] | None, files: list[dict] | None, kept: m.Job | None = None) -> tuple[str | None, list[str] | None]:
    """(jobs.up_mode, jobs.down_services): None for the usual way. What was saved goes when the steps can't do it any more."""
    if body.upMode is None:
        mode, picked = (kept.up_mode, kept.down_services) if kept else (None, None)
        if not composeup.can_down(script):
            return None, None
    else:
        mode, picked = body.upMode, list(dict.fromkeys(body.downServices if body.downServices is not None else (kept.down_services if kept else None) or []))
    if mode not in ("some", "down"):
        return None, None
    if bad := composeup.problem(script, mode, picked, executor.service_names(files or [])):
        raise HTTPException(400, f"배포 방식: {bad}")
    return mode, picked if mode == "some" else None


def check_auto_services(body: JobIn, script: list[dict[str, str]] | None, files: list[dict] | None, kept: m.Job | None = None) -> list[str] | None:
    """jobs.auto_services: None for all of them. What was saved goes when the steps can't start some alone any more."""
    picked = body.autoServices if body.autoServices is not None else (kept.auto_services if kept else None)
    if not picked:
        return None
    known = executor.service_names(files or [])
    if not any(u.whole for u in composeup.ups(script)):
        if body.autoServices is None:
            return None
        raise HTTPException(400, f"자동 배포할 서비스: {composeup.CANNOT_ONLY}")
    picked = composeup.only_of(picked, known)
    if bad := composeup.only_problem(script, picked, known):
        if body.autoServices is None:
            return None
        raise HTTPException(400, f"자동 배포할 서비스: {bad}")
    return picked


def check_watch(seconds: int | None, kept: int | None = None) -> int | None:
    """jobs.watch: 0..600 seconds, None for the default (which may change later)."""
    if seconds is None:
        return kept
    if not 0 <= seconds <= composestate.WATCH_MAX:
        raise HTTPException(400, f"올린 뒤 지켜보는 시간은 0초에서 {composestate.WATCH_MAX}초 사이로 적어 주세요. 0은 지켜보지 않아요.")
    return None if seconds == composestate.WATCH else seconds


NO_EDIT = "이 작업을 고칠 권한이 없어요."

# Activity log labels for PUT, in form order.
FIELD_LABELS = {
    "name": "이름", "playbook": "배포 방법", "files": "파일", "images": "추가 이미지", "vars": "플레이북 변수",
    "target": "배포 대상", "runUser": "실행 계정", "image": "이미지", "env": "환경 변수",
    "editors": "편집 권한", "hook": "자동 배포", "delay": "빌드 완료 대기 시간", "build": "빌드 레포", "links": "링크", "sites": "도메인", "detect": "변경 감지", "perImage": "이미지마다 버전", "verify": "배포 후 확인", "up": "배포 방식", "autoServices": "자동 배포할 서비스", "watch": "올린 뒤 지켜보기",
    "protected": "운영 보호", "lock": "동시 실행 잠금", "rollback": "실패 시 되돌리기",
}


# ---------- shared by create and update ----------

def check_name(db: Session, raw: str, self_id: str | None = None) -> str:
    name = raw.strip()
    if not name:
        raise HTTPException(400, "이름을 넣어 주세요.")
    q = select(m.Job).where(m.Job.name == name)
    if self_id:
        q = q.where(m.Job.id != self_id)
    if db.scalar(q):
        raise HTTPException(400, "같은 이름의 작업이 있어요.")
    return name


def check_target(db: Session, inventory: str, targets: list[str]) -> None:
    inv = db.scalar(select(m.Inventory).where(m.Inventory.name == inventory))
    if not inv:
        raise HTTPException(400, "인벤토리를 찾을 수 없어요.")
    if not inv.hosts:
        raise HTTPException(400, "인벤토리에 서버가 없어요. 서버를 먼저 추가해 주세요.")
    unknown = set(targets) - {h.grp for h in inv.hosts}
    if unknown:
        raise HTTPException(400, f"인벤토리에 없는 그룹이에요: {', '.join(sorted(unknown))}")


def check_editors(db: Session, ed: EditorsIn) -> dict[str, list[str]]:
    """Known group ids and member emails, de-duplicated in the order given."""
    groups = list(dict.fromkeys(g.strip() for g in ed.groups if g.strip()))
    members = list(dict.fromkeys(e.strip() for e in ed.members if e.strip()))
    known_groups = set(db.scalars(select(m.Group.id).where(m.Group.id.in_(groups)))) if groups else set()
    if missing := [g for g in groups if g not in known_groups]:
        raise HTTPException(400, f"없는 그룹이에요: {', '.join(missing)}")
    known_members = set(db.scalars(select(m.Member.email).where(m.Member.email.in_(members)))) if members else set()
    if missing := [e for e in members if e not in known_members]:
        raise HTTPException(400, f"없는 멤버예요: {', '.join(missing)}")
    return {"groups": groups, "members": members}


MAX_SCRIPT_STEPS, MAX_STEP_NAME, MAX_STEP_RUN = 20, 60, 4000
SERVICE_PATH_RE = re.compile(r"^/(?!.*(^|/)\.\.?(/|$))[A-Za-z0-9._/-]{1,254}$")


def check_service_path(text: str, job_name: str) -> str:
    """Absolute folder for an SSH script job; empty means /srv/<job slug>."""
    raw = text.strip()
    path = raw.rstrip("/") or ("/" if raw else f"/srv/{s.app_slug(job_name)}")
    if not SERVICE_PATH_RE.match(path):
        raise HTTPException(400, "서비스 경로는 /srv/api-server처럼 /로 시작하는 폴더예요. ..은 쓸 수 없어요.")
    return path


def check_script(steps: list[ScriptStep]) -> list[dict[str, str]]:
    """Validate SSH script steps and return them as stored ([{name, run}])."""
    if not steps:
        raise HTTPException(400, "스크립트 단계를 하나 이상 넣어 주세요.")
    if len(steps) > MAX_SCRIPT_STEPS:
        raise HTTPException(400, f"스크립트 단계는 {MAX_SCRIPT_STEPS}개까지 넣을 수 있어요.")
    out = []
    for i, st in enumerate(steps, 1):
        name, run = st.name.strip(), st.run.replace("\r\n", "\n").strip()
        if not name or len(name) > MAX_STEP_NAME:
            raise HTTPException(400, f"{i}번째 단계의 이름을 1~{MAX_STEP_NAME}자로 적어 주세요.")
        if not run:
            raise HTTPException(400, f"'{name}' 단계에 실행할 명령을 적어 주세요.")
        if len(run) > MAX_STEP_RUN or "\x00" in run:
            raise HTTPException(400, f"'{name}' 단계의 명령이 너무 길거나 쓸 수 없는 문자가 있어요.")
        out.append({"name": name, "run": run})
    return out


VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,23}$")
RESERVED_VARS = {"SERVICE_PATH", "ENV_FILE", "IMAGE", "IMAGE_TAG", "IMAGE_REF", "ROLLOUT_SERVICES"}
MAX_EXTRA_IMAGES = 10


BRANCH_RE = re.compile(r"^[^\s~^:?*\[\\]{1,255}$")
MAX_LINKS = 20


def check_build_repos(items: list[BuildRepoIn], image: str | None, extras: list[dict], current: list[dict]) -> list[dict]:
    """Rows for Job.build_repos. Saving them says which images each repo builds, so none needs a check any more."""
    if len(items) > buildrepos.MAX_ROWS:
        raise HTTPException(400, f"빌드 레포는 {buildrepos.MAX_ROWS}개까지 넣을 수 있어요.")
    out: list[dict] = []
    for it in items:
        text = it.url.strip()
        if not text:
            raise HTTPException(400, "빌드 레포 주소를 넣어 주세요. 예: https://github.com/acme/web")
        found = buildrepos.parse_url(text)
        if not found and any(not r["url"] and r["repo"] == text for r in current):
            found = "", text  # migrated without an address
        if not found:
            raise HTTPException(400, "빌드 레포는 https://로 시작하는 저장소 주소를 그대로 붙여 넣어 주세요. 예: https://github.com/acme/web")
        url, repo = found
        branch = it.branch.strip()
        if branch and not BRANCH_RE.match(branch):
            raise HTTPException(400, f"브랜치 이름 {branch}을(를) 확인해 주세요.")
        if any(r["repo"] == repo and buildrepos.host_of(r["url"]) == buildrepos.host_of(url) and (r["branch"] or "") == branch for r in out):
            raise HTTPException(400, f"{url or repo}{f' ({branch})' if branch else ''}을(를) 두 번 넣었어요. 한 줄에서 이미지를 함께 골라 주세요.")
        try:
            images = buildrepos.pick_images(it.images, it.on, image, extras)
        except ValueError as e:
            raise HTTPException(400, f"{url or repo}: {e}") from e
        out.append({"url": url, "repo": repo, "branch": branch or None, "images": images, "on": it.on, "check": False})
    return out


def share_links(db: Session, job: m.Job, before: list[dict]) -> None:
    """Images someone just gave a repo in this job get it in the other jobs that use them and have none."""
    had = {ref for r in before for ref in r["images"]}
    db.flush()
    for r in job.build_repos:
        for ref in r["images"]:
            if r["url"] and not r["check"] and ref not in had:
                githooks.link_image(db, ref, r["url"])


def check_links(items: list[LinkIn]) -> list[dict[str, str]] | None:
    """Web links: http(s) addresses only, each with a name (the host when left empty)."""
    out: list[dict[str, str]] = []
    for it in items:
        url = it.url.strip()
        if not url and not it.name.strip():
            continue
        if "://" not in url:
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:(?!\d)", url):  # javascript:, mailto:, data: … (host:port is fine)
                raise HTTPException(400, f"링크는 http:// 나 https:// 주소만 넣을 수 있어요: {url}")
            url = "https://" + url
        u = urlparse(url)
        if u.scheme not in ("http", "https") or not u.netloc or len(url) > 2000 or any(c.isspace() for c in url):
            raise HTTPException(400, f"링크 {it.url or '(빈 칸)'}을(를) 확인해 주세요. 예: https://test.domain.com")
        out.append({"name": (it.name.strip() or u.netloc)[:80], "url": url})
    if len(out) > MAX_LINKS:
        raise HTTPException(400, f"링크는 {MAX_LINKS}개까지 넣을 수 있어요.")
    return out or None


def check_sites(db: Session, items: list[SiteIn], self_id: str | None) -> list[dict[str, str]]:
    """도메인: each once, each with a target, none another job routes."""
    out: list[dict[str, str]] = []
    for it in items:
        if not it.domain.strip() and not it.target.strip():
            continue
        try:
            site = {"domain": jobsites.clean_domain(it.domain), "target": jobsites.clean_target(it.target)}
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if any(x["domain"] == site["domain"] for x in out):
            raise HTTPException(400, f"도메인 {site['domain']}을(를) 두 번 넣었어요.")
        out.append(site)
    if len(out) > jobsites.MAX_SITES:
        raise HTTPException(400, f"도메인은 {jobsites.MAX_SITES}개까지 넣을 수 있어요.")
    taken = {x["domain"]: j.name for j in db.scalars(select(m.Job).where(m.Job.sites.is_not(None)))
             if j.id != self_id for x in jobsites.active(j.sites)}
    for x in out:
        if x["domain"] in taken:
            raise HTTPException(400, f"도메인 {x['domain']}은(는) 배포 작업 '{taken[x['domain']]}'에서 이미 쓰고 있어요.")
    return out


def with_site_links(links: list[dict[str, str]] | None, sites: list[dict[str, str]], before: list[dict[str, str]]) -> list[dict[str, str]] | None:
    """A domain just added becomes a link too (https://<domain>), unless a link already goes there."""
    out = list(links or [])
    hosts = {urlparse(x["url"]).hostname for x in out}
    for x in sites:
        if x["domain"] not in hosts and x["domain"] not in {b["domain"] for b in before} and len(out) < MAX_LINKS:
            out.append({"name": x["domain"], "url": f"https://{x['domain']}"})
    return out or None


def image_services_of(job: m.Job) -> dict[str, list[str]]:
    return bundles.job_image_services(job.files, job.extra_images)


def derived_images(db: Session, files: list[dict] | None, current: list[dict] | None,
                   per_image: bool = False) -> tuple[str | None, list[dict]]:
    """SSH script jobs track what their files name, so nobody enters it twice.

    Returns (main image ref, other watched images). `${IMAGE_TAG}` is the main image; `${NAME_TAG}` becomes
    variable NAME; a written tag is watched too (a new push redeploys, the file decides the version).

    per_image (the job's 이미지마다 버전): a variable read by different images gives each image a variable of its own
    (fileVar keeps the one the file reads; executor.per_image_files points the image: lines at theirs), so
    `api:${TAG}` and `web:${TAG}` get a version each. Off: they share one version, as before.
    """
    before = {(x["ref"], x.get("var", "")): x for x in current or []}
    found: list[tuple[str, dict]] = []
    for it in bundles.file_images(files or []):
        try:
            found.append((s.parse_image(it["ref"])[0], it))  # docker.io/library/... for Docker Hub names
        except HTTPException:
            continue
    readers: dict[str, set[str]] = {}
    for ref, it in found:
        if it.get("tagVar"):
            readers.setdefault(it["tagVar"], set()).add(ref)
    shared = {v for v, refs in readers.items() if len(refs) > 1} if per_image else set()
    main: str | None = None
    out: list[dict] = []
    taken = {(it["var"] or "") for _, it in found if it.get("tagVar") not in shared}

    def own_var(ref: str, file_var: str) -> str:
        """The variable of an image whose file variable other images read too: the one it had, else from its name."""
        had = next((x["var"] for x in current or [] if x["ref"] == ref and x.get("fileVar") == file_var), "")
        base = had or repofiles.var_name(ref) or "IMAGE"
        name, n = base, 2
        while name in taken or not VAR_RE.match(name) or {f"{name}_IMAGE", f"{name}_TAG", f"{name}_IMAGE_REF"} & RESERVED_VARS:
            name, n = f"{base[:21]}_{n}", n + 1
        taken.add(name)
        return name

    for ref, it in found:
        file_var = it.get("tagVar") or ""
        if it["var"] == "" and (main is None or main == ref or file_var not in shared):
            main = main or ref
            s.ensure_image(db, ref, "latest")
            continue
        if file_var in shared:
            if any(x["ref"] == ref and x.get("fileVar") == file_var for x in out):
                continue  # api and scheduler run the same image: one version
            var = own_var(ref, file_var)
            s.ensure_image(db, ref, "latest")
            had = before.get((ref, var)) or next((x for x in current or [] if x["ref"] == ref and x.get("var")), {})
            out.append({"ref": ref, "var": var, "defaultTag": "latest", "literal": None, "fileVar": file_var,
                        "tagNow": had.get("tagNow", "-")})
            continue
        var = it["var"] or ""
        names = {f"{var}_IMAGE", f"{var}_TAG", f"{var}_IMAGE_REF", it.get("tagVar") or ""}
        if var and (not VAR_RE.match(var) or names & RESERVED_VARS):
            continue
        if any(x["ref"] == ref and x["var"] == var for x in out):
            continue  # images may share a variable (one version for backend and frontend)
        s.ensure_image(db, ref, "latest")
        item = {"ref": ref, "var": var, "defaultTag": "latest", "literal": it["literal"],
                "tagNow": before.get((ref, var), {}).get("tagNow", "-")}
        if var and it.get("tagVar") and it["tagVar"] != f"{var}_TAG":
            item["tagVar"] = it["tagVar"]  # ${APP_VERSION}: the file reads this name, so the run exports it too
        out.append(item)
    return main, out


def check_extra_images(db: Session, items: list[ExtraImageIn], current: list[dict] | None) -> list[dict[str, str]]:
    """Validate extra watched images; register them so new tags and webhooks are tracked. Keeps tagNow of unchanged ones."""
    if len(items) > MAX_EXTRA_IMAGES:
        raise HTTPException(400, f"이미지는 {MAX_EXTRA_IMAGES}개까지 더할 수 있어요.")
    before = {(x["ref"], x["var"]): x for x in current or []}
    out, seen = [], set()
    for it in items:
        var = it.var.strip().upper()
        if not VAR_RE.match(var):
            raise HTTPException(400, f'변수 이름 "{it.var}"은(는) 쓸 수 없어요. 영문 대문자, 숫자, _로 적어 주세요. 예: API')
        names = {f"{var}_IMAGE", f"{var}_TAG", f"{var}_IMAGE_REF"}
        if names & RESERVED_VARS or var in seen:
            raise HTTPException(400, f"변수 이름 {var}이(가) 다른 이미지나 Wharfline 변수와 겹쳐요.")
        seen.add(var)
        ref, tag = s.parse_image(it.image.strip())
        s.ensure_image(db, ref, tag)
        db.flush()
        out.append({"ref": ref, "var": var, "defaultTag": tag, "tagNow": before.get((ref, var), {}).get("tagNow", "-")})
    return out


MAX_FILE_VERSIONS = 50


def check_hook_rule(rule: str) -> str:
    rule = rule.strip() or "v"
    if rule in githooks.HOOK_RULES:
        return rule
    if rule.startswith("re:") and 3 < len(rule) <= 200:
        try:
            re.compile(rule[3:])
            return rule
        except re.error as e:
            raise HTTPException(400, f"자동 배포 규칙의 정규식이 틀렸어요: {e}") from e
    raise HTTPException(400, "자동 배포 규칙은 v, 날짜, 전부, 또는 정규식(re:…) 중에서 골라 주세요.")


def file_changes(old: list[dict] | None, new: list[dict] | None) -> dict[str, list[str]]:
    a = {f["path"]: f["content"] for f in old or []}
    b = {f["path"]: f["content"] for f in new or []}
    return {"added": sorted(set(b) - set(a)), "changed": sorted(p for p in set(a) & set(b) if a[p] != b[p]),
            "removed": sorted(set(a) - set(b))}


def save_file_version(db: Session, job: m.Job, old: list[dict] | None, new: list[dict] | None) -> bool:
    """A new version of the job's files when they changed. Keeps the last MAX_FILE_VERSIONS versions."""
    changes = file_changes(old, new)
    if not any(changes.values()):
        return False
    ver = (job.files_ver or 0) + 1
    db.add(m.JobFileVersion(job_id=job.id, ver=ver, files=list(new or []), changes=changes, created_at=time.time(),
                            created_by=s.actor_name(db)))
    job.files_ver = ver
    stale = db.scalars(select(m.JobFileVersion).where(m.JobFileVersion.job_id == job.id, m.JobFileVersion.ver <= ver - MAX_FILE_VERSIONS))
    for v in stale:
        db.delete(v)
    return True


BAD_COMPOSE_PATH = ("compose 파일은 docker-compose.yml, docker-compose.yaml, compose.yml, compose.yaml 중 하나예요. "
                    "예: docker-compose.yml, deploy/compose.yaml")
COMPOSE_STEPS = [
    {"name": "이미지 받기", "run": 'cd "$SERVICE_PATH"\ndocker compose pull'},
    {"name": "컨테이너 교체", "run": 'cd "$SERVICE_PATH"\ndocker compose up -d --remove-orphans'},
    {"name": "정리", "run": "docker image prune -f"},
]


def compose_files(files: list[dict] | None) -> list[dict]:
    """A Compose job has exactly one file, saved under one of the names docker compose finds on its own
    (the uploaded file's name when it is one of them, else docker-compose.yml)."""
    if not files or len(files) != 1 or not files[0]["content"].strip():
        raise HTTPException(400, "compose 파일을 넣어 주세요.")
    base = files[0]["path"].replace("\\", "/").rsplit("/", 1)[-1]
    return [{"path": base if bundles.is_compose_name(base) else bundles.DEFAULT_COMPOSE, "content": files[0]["content"]}]


def compose_path_ok(path: str) -> bool:
    return bool(s.PLAYBOOK_PATH_RE.match(path)) and bundles.is_compose_name(path)


def resolve_playbook(db: Session, body: JobIn) -> tuple[m.Repo | None, str | None, str | None, str, list[dict[str, str]] | None, str | None]:
    """Validate the deploy method + image; reuse or create the repo and register the image.

    Returns (repo, path, image ref, tag, script, service path). An SSH script job has no repo or path.
    """
    pb = body.playbook
    image_text = body.image.strip()
    ref, tag = s.parse_image(image_text) if image_text else (None, "latest")
    script = service_path = None
    if body.compose is not None:
        if pb.source != "script":
            raise HTTPException(400, "Compose 배포는 SSH로 실행해요. 배포 방법을 확인해 주세요.")
        body.script = [ScriptStep(**st) for st in COMPOSE_STEPS]
    if pb.source == "script":
        script = check_script(body.script)
        service_path = check_service_path(body.servicePath, body.name)
        repo, path = None, None
        if body.compose is not None and body.compose.url.strip():
            path = body.compose.path.strip()
            if not compose_path_ok(path):
                raise HTTPException(400, BAD_COMPOSE_PATH)
            repo = s.ensure_git_repo(db, body.compose.url, body.compose.branch, body.compose.key.strip())
        elif body.compose is None and body.repoSource is not None and body.repoSource.url.strip():
            path = body.repoSource.path.strip()
            if not s.PLAYBOOK_PATH_RE.match(path) or not (bundles.is_compose_name(path) or repodetect.is_prod_name(path)):
                raise HTTPException(400, "가져올 compose 파일의 경로를 확인해 주세요. 예: docker-compose.yml, deploy/compose.prod.yaml")
            repo = s.ensure_git_repo(db, body.repoSource.url, body.repoSource.branch, body.repoSource.key.strip())
    elif pb.source == "builtin":
        if not ref:
            raise HTTPException(400, "기본 플레이북은 띄울 이미지가 있어야 해요.")
        repo, path = s.builtin_repo(db), s.BUILTIN_BOOK
    elif pb.source == "upload":
        path = pb.path.strip()
        if not s.PLAYBOOK_PATH_RE.match(path):
            raise HTTPException(400, "실행할 플레이북을 골라 주세요. 올린 파일 중 .yml 파일이에요.")
        repo = None
    else:
        path = pb.path.strip()
        if not s.PLAYBOOK_PATH_RE.match(path):
            raise HTTPException(400, BAD_PATH)
        repo = s.ensure_git_repo(db, pb.url, pb.branch, pb.key.strip())
    if ref:
        s.ensure_image(db, ref, tag)
    return repo, path, ref, tag, script, service_path


def playbook_files(files: list[FileIn] | None, book: str, current: list[dict] | None = None) -> list[dict[str, str]]:
    """An uploaded playbook's files: checked like script files, holding the playbook, and no private key.

    files None keeps the current ones (edit without a new upload)."""
    if files is None:
        if not current:
            raise HTTPException(400, "플레이북 파일을 올려 주세요.")
        out = [dict(f) for f in current]
    else:
        out = bundles.check_files([f.model_dump() for f in files])
    if not any(f["path"] == book for f in out):
        raise HTTPException(400, f"올린 파일에 {book}이(가) 없어요.")
    bad = next((f["path"] for f in out if bundles.PRIVATE_KEY.search(f["content"])), None)
    if bad:
        raise HTTPException(400, f"{bad}은(는) 개인키로 보여요. 개인키는 플레이북과 함께 올리지 않아요.")
    return out


def existing_env(db: Session, env_name: str | None) -> str:
    if not s.env_by_name(db, env_name or ""):
        raise HTTPException(400, "저장된 환경 변수를 찾을 수 없어요.")
    return env_name or ""


NO_ATTACH = "이 환경 변수 세트를 작업에 넣을 권한이 없어요. Owner나 Admin에게 부탁해 주세요."


def attachable_env(db: Session, me: m.Member | None, env_name: str | None, current: str = "") -> str:
    """A saved set picked for a job. The one the job has now always stays; another needs store.can_attach_env."""
    name = existing_env(db, env_name)
    if name != current and not s.can_attach_env(db, me, db.scalar(select(m.EnvSet).where(m.EnvSet.name == name))):
        raise HTTPException(403, NO_ATTACH)
    return name


def new_env_set(db: Session, job_name: str, vars_: list[list[str]], text: str | None = None) -> str:
    """A new .env set named after the job ("api · prod" -> "api.prod")."""
    env_name = re.sub(r"\s+", "-", re.sub(r"\s*·\s*", ".", job_name))
    if s.env_by_name(db, env_name):
        raise HTTPException(400, f"환경 변수 {env_name}이(가) 이미 있어요. '저장된 것 쓰기'를 골라 주세요.")
    s.validate_vars(vars_)
    env = m.EnvSet(id=s.new_id("e"), name=env_name, ver=1, updated=f"방금 · {s.actor_name(db)}")
    env.set_vars(vars_, text)
    db.add(env)
    return env_name


# ---------- playbook variables (Git playbook jobs only) ----------

NOT_GIT_PLAY = "플레이북 변수는 Git 플레이북 작업에서만 쓸 수 있어요."
PLAY_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
MAX_PLAY_VARS, MAX_PLAY_VALUE = 50, 4096
# Variables Wharfline passes to every playbook (runner.extra_vars); extra images add <var>_image, <var>_tag, <var>_image_ref.
WHARFLINE_PLAY_VARS = {"image", "image_tag", "image_ref", "env_file", "app_name", "registry_host", "registry_user",
                       "registry_password", "env_src"}
# Connection settings and magic variables a playbook variable must never override.
ANSIBLE_CONN_RE = re.compile(r"^ansible_(host|port|user|password|pass|ssh_\w*|private_key_file|become\w*|sudo\w*|su\w*|connection"
                             r"|shell_\w*|python_interpreter|remote_\w*|timeout|pipelining)$")
ANSIBLE_SPECIAL = {"hostvars", "groups", "group_names", "inventory_hostname", "inventory_hostname_short", "play_hosts",
                   "ansible_play_hosts", "environment", "omit"}


def reserved_play_var(name: str, extra_images: list[dict] | None) -> bool:
    if name in WHARFLINE_PLAY_VARS or name in ANSIBLE_SPECIAL or ANSIBLE_CONN_RE.match(name):
        return True
    image_vars = runner.extra_image_vars({"extraImages": extra_images or []})
    return name in {k.lower() for k in image_vars}


def clean_play_vars(pairs: list[list[str]]) -> list[list[str]]:
    """[[name, value], ...] with names trimmed; each name and value checked on its own."""
    out = []
    for pair in pairs:
        if len(pair) != 2:
            raise HTTPException(400, "변수는 [이름, 값] 형식이어야 해요.")
        name, value = pair[0].strip(), pair[1]
        if not PLAY_VAR_RE.match(name):
            raise HTTPException(400, f'"{name or "(빈 이름)"}"은(는) 변수 이름으로 쓸 수 없어요. 영문, 숫자, _로 적고 숫자로 시작하지 않게 해 주세요.')
        if len(value) > MAX_PLAY_VALUE:
            raise HTTPException(400, f"{name} 값이 너무 길어요 (최대 {MAX_PLAY_VALUE}자).")
        out.append([name, value])
    return out


def check_play_var_names(names: list[str], extra_images: list[dict] | None) -> None:
    """Plain and secret names together: at most MAX_PLAY_VARS, no repeats, none Wharfline or Ansible uses."""
    if len(names) > MAX_PLAY_VARS:
        raise HTTPException(400, f"플레이북 변수는 일반과 비밀을 합쳐 {MAX_PLAY_VARS}개까지 넣을 수 있어요.")
    seen: set[str] = set()
    for name in names:
        if reserved_play_var(name, extra_images):
            raise HTTPException(400, f"변수 이름 {name}은(는) Wharfline이나 Ansible 접속에 쓰는 이름이라 쓸 수 없어요.")
        if name in seen:
            raise HTTPException(400, f"변수 이름 {name}이(가) 두 번 들어 있어요.")
        seen.add(name)


def resolve_play_vars(db: Session, me: m.Member | None, body: JobIn, job: m.Job | None,
                      extra_images: list[dict] | None) -> tuple[list[list[str]] | None, list[list[str]], list[list[str]]]:
    """Validate the playbook variables. Returns (play_vars to store, secret vars to store, the job's current secret vars).

    Writing secret values (new ones, a copy, or changing/removing saved ones) needs the "env" permission;
    changing saved ones also needs a recent password check, like pasting over a .env.
    """
    git = body.playbook.source in ("git", "upload")  # playbooks the member brings (not the built-in one)
    copy_from = (body.copySecretVarsFrom or "").strip() if job is None else ""  # create only
    if not git and (body.playVars or body.secretVars or copy_from):
        raise HTTPException(400, NOT_GIT_PLAY)
    row = db.get(m.JobSecretVars, job.id) if job else None
    current = row.get_vars() if row else []
    if not git:
        plain, secret = None, []
    else:
        plain = clean_play_vars(body.playVars)
        base = current
        if copy_from:
            src = db.get(m.Job, copy_from)
            if not src or not s.can_see_job(s.current_member(db), src):
                raise HTTPException(400, "복제할 작업을 찾을 수 없어요.")
            src_row = db.get(m.JobSecretVars, src.id)
            base = src_row.get_vars() if src_row else []
        keep = {n.strip() for n in body.keepSecretVars}
        if keep:  # new values for some, the saved value for the names kept
            typed = clean_play_vars(body.secretVars or [])
            have = {k for k, _ in typed}
            secret = typed + [[k, v] for k, v in base if k in keep and k not in have]
        elif body.secretVars is not None:
            secret = clean_play_vars(body.secretVars)
        else:
            secret = base  # edit without new values: keep the saved ones (복제: the source's)
        check_play_var_names([k for k, _ in plain] + [k for k, _ in secret], extra_images)
    if secret != current:
        if not s.can(me, "env"):
            raise HTTPException(403, s.NO_PERM)
        if current and not s.sudo_active(db):
            raise HTTPException(403, "sudo_required")
    return plain, secret, current


def save_secret_vars(db: Session, job_id: str, vars_: list[list[str]]) -> None:
    """Replace the job's secret variables; an empty list removes them."""
    row = db.get(m.JobSecretVars, job_id)
    if not vars_:
        if row:
            db.delete(row)
        return
    if not row:
        row = m.JobSecretVars(job_id=job_id)
        db.add(row)
    row.set_vars(vars_)


# ---------- endpoints ----------

@router.post("/jobs", dependencies=[Depends(require("job_create"))])
def create_job(body: JobIn, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
               who: m.Member | None = Depends(viewer)):
    me = s.current_member(db)
    if body.envMode == "paste" and not s.can(me, "env_write"):
        raise HTTPException(403, s.NO_PERM)  # pasting writes new .env values
    if not s.can(me, "run_protected"):
        body.protected, body.hook, body.hookRule = True, False, "v"  # Operators, Deployers: protected on, auto-deploy off
        body.buildRepos, body.autoDelay, body.sites = None, None, None
    name = check_name(db, body.name)
    check_target(db, body.inventory, body.targets)
    editors = check_editors(db, body.editors)
    repo, path, ref, tag, script, service_path = resolve_playbook(db, body)
    db.flush()

    if body.envMode == "none":
        env_name = ""  # no .env for this job; one can be attached later
    elif body.envMode == "existing":
        env_name = attachable_env(db, me, body.envName)
    elif body.envMode == "copy":  # 복제: the values of another set, in a set of its own (never shown to the member)
        src = db.scalar(select(m.EnvSet).where(m.EnvSet.name == existing_env(db, body.envName)))
        if not s.can_copy_env(db, me, src):
            raise HTTPException(403, NO_ATTACH)
        env_name = new_env_set(db, name, *src.get_payload())
    else:
        env_name = new_env_set(db, name, vars_from(body.envVars, body.envText), body.envText)

    files = bundles.check_files([f.model_dump() for f in body.files or []]) if script is not None else None
    if body.playbook.source == "upload":
        files = playbook_files(body.files, path or "")
    if body.compose is not None:
        files = compose_files(files)
    per_image = True if body.tagPerImage is None else body.tagPerImage
    if script is not None:  # SSH script: tracked images come from the files
        ref, extras = derived_images(db, files, None, per_image)
        tag = "latest"
    else:
        extras = check_extra_images(db, body.extraImages, None)
    play_vars, secret_vars, _ = resolve_play_vars(db, me, body, None, extras)
    up = check_up(body, script, files)
    job = m.Job(
        id=s.new_id("j"), name=name, image=ref, default_tag=tag, repo=repo.name if repo else None, book=path, script=script, service_path=service_path,
        files=files,
        extra_images=extras,
        inventory=body.inventory, targets=body.targets, env=env_name, hook=body.hook, hook_rule=check_hook_rule(body.hookRule), protected=body.protected,
        lock=body.lock, rollback=body.rollback, editors=editors, created_by=me.email if me else None, auto_delay=check_auto_delay(body.autoDelay),
        play_vars=play_vars, compose=body.compose is not None, run_user=check_run_user(body.runUser),
        detect_changes=bool(body.detectChanges) and repo is not None and script is not None, verify=verifier.check(body.verify),
        tag_per_image=per_image,
        up_mode=up[0], down_services=up[1], auto_services=check_auto_services(body, script, files), watch=check_watch(body.watch),
    )
    refs = buildrepos.refs_of(ref, extras)
    job.build_repos = githooks.with_known(db, check_build_repos(body.buildRepos or [], ref, extras, []), refs, refs)
    sites = check_sites(db, body.sites or [], None)
    job.sites = sites or None
    job.links = with_site_links(check_links(body.links or []), sites, [])
    db.add(job)
    share_links(db, job, [])
    save_secret_vars(db, job.id, secret_vars)
    save_file_version(db, job, None, job.files)
    how = f"{repo.name}/{path}" if repo else f"올린 플레이북 {path}" if body.playbook.source == "upload" else f"SSH 스크립트 {len(script or [])}단계"
    s.log_act(db, "배포 작업 생성", f"{name} · {how}")
    db.commit()
    return job_view(db, job, scope, who)


@router.put("/jobs/{job_id}", dependencies=[Depends(require("job_edit"))])
def update_job(job_id: str, body: JobUpdate, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
               who: m.Member | None = Depends(viewer)):
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    if not s.can_edit(me, job):  # the signed-in member, never the X-View-As preview
        raise HTTPException(403, NO_EDIT)
    if job.deploy_kind != "compose":
        raise HTTPException(400, "쿠버네티스 작업은 쿠버네티스 작업 편집 화면에서 고쳐 주세요.")  # routers/kubernetes.py
    if not s.can(me, "run_protected"):
        body.protected, body.hook, body.hookRule = job.protected, job.hook, job.hook_rule  # Operators and Deployers can't change 운영 보호 or 자동 배포
        body.autoDelay = job.auto_delay
        body.buildRepos = None  # nor where auto-deploys come from
        body.sites = None  # nor which domains the servers' proxy routes to it
    name = check_name(db, body.name, self_id=job.id)
    check_target(db, body.inventory, body.targets)
    editors = check_editors(db, body.editors)

    # Pasting over the job's current set overwrites secrets: that needs a recent password re-check.
    current_set = db.scalar(select(m.EnvSet).where(m.EnvSet.name == job.env)) if job.env else None
    # It also replaces the whole set, so it takes someone who may see it; Operators change single variables (PATCH /envs).
    if body.envMode == "paste" and not s.can(me, "env" if current_set else "env_write"):
        raise HTTPException(403, s.NO_PERM)
    if body.envMode == "paste" and current_set and not s.sudo_active(db):
        raise HTTPException(403, "sudo_required")

    repo, path, ref, tag, script, service_path = resolve_playbook(db, body)
    if script is not None and body.compose is None and body.repoSource is None and repofiles.from_repo(job) and not job.compose:
        repo, path = db.scalar(select(m.Repo).where(m.Repo.name == job.repo)), job.book  # not sent: kept
    detect = job.detect_changes if body.detectChanges is None else body.detectChanges
    db.flush()
    files = None if script is None else job.files if body.files is None else bundles.check_files([f.model_dump() for f in body.files])
    if body.playbook.source == "upload":
        files = playbook_files(body.files, path or "", job.files if job.repo is None and job.script is None else None)
    if body.compose is not None:
        files = compose_files(files)
    per_image = job.tag_per_image if body.tagPerImage is None else body.tagPerImage
    if script is not None:  # SSH script: tracked images come from the files
        ref, extra_images = derived_images(db, files, job.extra_images, per_image)
        tag = "latest"
    else:
        extra_images = check_extra_images(db, body.extraImages, job.extra_images)
    play_vars, secret_vars, current_secret = resolve_play_vars(db, me, body, job, extra_images)

    changed: list[str] = []
    env_name = job.env
    if body.envMode == "none":
        env_name = ""
    elif body.envMode == "existing":
        env_name = attachable_env(db, me, body.envName, job.env)
    elif body.envMode == "paste":
        new_vars = vars_from(body.envVars, body.envText)
        if current_set:
            s.validate_vars(new_vars)
            cur_vars, cur_text = current_set.get_payload()
            text_changed = body.envText is not None and body.envText != (cur_text if cur_text is not None else plain_text(cur_vars))
            if any(s.diff_vars(cur_vars, new_vars).values()) or text_changed:
                replace_vars(current_set, new_vars, f"방금 · {s.actor_name(db)}", body.envText)
                changed.append("env")
        else:
            env_name = new_env_set(db, name, new_vars, body.envText)

    new = {
        "name": name, "playbook": (repo.name if repo else None, path, script, service_path, body.compose is not None), "files": files, "images": [{k: x.get(k) for k in ("ref", "var", "defaultTag", "literal", "tagVar", "fileVar")} for x in extra_images], "target": (body.inventory, list(body.targets)),
        "image": (ref, tag), "env": env_name, "editors": editors,
        "hook": (body.hook, check_hook_rule(body.hookRule)), "delay": check_auto_delay(body.autoDelay),
        "protected": body.protected, "lock": body.lock, "rollback": body.rollback,
        "vars": (play_vars or [], secret_vars),  # secret values are compared, never logged
        "runUser": check_run_user(body.runUser),
        "detect": bool(detect) and repo is not None and script is not None, "perImage": per_image,
        "build": buildrepos.refit(job.build_repos, ref, extra_images) if body.buildRepos is None
        else check_build_repos(body.buildRepos, ref, extra_images, job.build_repos), "links": (job.links or None) if body.links is None else check_links(body.links),
        "sites": jobsites.active(job.sites) if body.sites is None else check_sites(db, body.sites, job.id),
        "verify": job.verify if body.verify is None else verifier.check(body.verify),
        "up": check_up(body, script, files, job), "autoServices": check_auto_services(body, script, files, job), "watch": check_watch(body.watch, job.watch),
    }
    new["links"] = with_site_links(new["links"], new["sites"], jobsites.active(job.sites))
    old = {
        "name": job.name, "playbook": (job.repo, job.book, job.script, job.service_path, job.compose), "files": job.files,
        "images": [{k: x.get(k) for k in ("ref", "var", "defaultTag", "literal", "tagVar", "fileVar")} for x in job.extra_images or []], "target": (job.inventory, list(job.targets or [])),
        "image": (job.image, job.default_tag), "env": job.env, "editors": job.to_dict()["editors"],
        "hook": (job.hook, job.hook_rule), "delay": job.auto_delay,
        "protected": job.protected, "lock": job.lock, "rollback": job.rollback,
        "vars": ([list(x) for x in job.play_vars or []], current_secret),
        "runUser": job.run_user,
        "build": job.build_repos or [], "links": job.links or None,
        "sites": jobsites.active(job.sites),
        "detect": job.detect_changes, "perImage": job.tag_per_image, "verify": job.verify, "up": (job.up_mode, job.down_services), "autoServices": job.auto_services, "watch": job.watch,
    }
    refs, had = buildrepos.refs_of(ref, extra_images), buildrepos.refs_of(job.image, job.extra_images)
    new["build"] = githooks.with_known(db, new["build"], refs, [r for r in refs if r not in had])
    changed += [k for k in new if new[k] != old[k] and k not in changed]

    job.name, job.repo, job.book, job.script, job.service_path = name, repo.name if repo else None, path, script, service_path
    job.compose = body.compose is not None
    save_file_version(db, job, job.files, files)
    job.files, job.extra_images = files, extra_images
    job.inventory, job.targets = body.inventory, list(body.targets)
    job.image, job.default_tag = ref, tag
    job.env, job.editors = env_name, editors
    job.hook, job.protected, job.lock, job.rollback = body.hook, body.protected, body.lock, body.rollback
    job.hook_rule = check_hook_rule(body.hookRule)
    job.auto_delay = new["delay"]
    if secret_vars != current_secret:
        save_secret_vars(db, job.id, secret_vars)
    job.play_vars = play_vars
    job.run_user = new["runUser"]
    job.build_repos = new["build"]
    job.detect_changes, job.verify, job.watch = new["detect"], new["verify"], new["watch"]
    job.tag_per_image = per_image
    job.up_mode, job.down_services = new["up"]
    job.auto_services = new["autoServices"]
    job.links = new["links"]
    job.sites = jobsites.merge(job.sites, new["sites"])
    share_links(db, job, old["build"])

    if changed:
        labels = ", ".join(FIELD_LABELS[k] for k in FIELD_LABELS if k in changed)
        s.log_act(db, "배포 작업 수정", f"{name} · {labels}")
    db.commit()
    db.refresh(job)  # reload playbook_repo when the repo changed
    return job_view(db, job, scope, who)


class JobFilesIn(BaseModel):
    files: list[FileIn]
    filesVer: int | None = None  # the version the editor opened: someone else saving in between is a 409


@router.put("/jobs/{job_id}/files", dependencies=[Depends(require("job_edit"))])
def update_job_files(job_id: str, body: JobFilesIn, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
                     who: m.Member | None = Depends(viewer)):
    """The job's files only, from the job page: the same checks as saving the whole job, the rest kept as it is."""
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    if not s.can_edit(me, job):
        raise HTTPException(403, NO_EDIT)
    if job.deploy_kind != "compose" or job.script is None:
        raise HTTPException(400, "이 작업은 파일을 따로 두지 않아요.")
    if job.repo:
        raise HTTPException(400, "저장소에서 가져오는 파일이에요. 저장소에서 고쳐 주세요.")
    if body.filesVer is not None and body.filesVer != (job.files_ver or 0):
        raise HTTPException(409, "그사이 다른 사람이 파일을 고쳤어요. 다시 열어서 고쳐 주세요.")
    files = bundles.check_files([f.model_dump() for f in body.files])
    if job.compose:
        files = compose_files(files)
    ref, extra_images = derived_images(db, files, job.extra_images, job.tag_per_image)
    kept = SimpleNamespace(upMode=None, downServices=None, autoServices=None)  # 배포 방식 and 자동 배포할 서비스 as saved
    up = check_up(kept, job.script, files, job)  # type: ignore[arg-type]
    auto = check_auto_services(kept, job.script, files, job)  # type: ignore[arg-type]
    if not save_file_version(db, job, job.files, files):
        return job_view(db, job, scope, who)
    refs = buildrepos.refs_of(ref, extra_images)
    had = buildrepos.refs_of(job.image, job.extra_images)
    build = githooks.with_known(db, buildrepos.refit(job.build_repos, ref, extra_images), refs, [r for r in refs if r not in had])
    old_build = job.build_repos or []
    job.files, job.extra_images, job.image, job.default_tag = files, extra_images, ref, "latest"
    job.up_mode, job.down_services = up
    job.auto_services = auto
    job.build_repos = build
    share_links(db, job, old_build)
    s.log_act(db, "배포 작업 수정", f"{job.name} · 파일 (v{job.files_ver})")
    db.commit()
    db.refresh(job)
    return job_view(db, job, scope, who)


@router.delete("/jobs/{job_id}", dependencies=[Depends(require("job_edit")), Depends(require_sudo)])
def delete_job(job_id: str, db: Session = Depends(get_db)):
    """Delete a deploy job and its file versions. Its runs stay in the history; its .env set and images stay too.

    Nothing on the servers changes: running containers keep running.
    """
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    if not s.can_edit(me, job) or (job.protected and not s.can(me, "run_protected")):
        raise HTTPException(403, NO_EDIT)
    busy = db.scalar(select(m.Run.no).where(m.Run.job_id == job.id, m.Run.status.in_(("run", "approval", "queued"))).limit(1))
    if busy:
        raise HTTPException(400, f"#{busy} 실행이 진행 중이거나 승인이나 차례를 기다리고 있어 지울 수 없어요. 끝나거나 취소된 뒤에 지워 주세요.")
    s.log_act(db, "배포 작업 삭제", job.name, "warn")
    db.delete(job)  # file versions and secret playbook variables go with it (ON DELETE CASCADE)
    db.commit()
    return {"ok": True}


class ComposeFetchIn(BaseModel):
    url: str
    branch: str = "main"
    path: str
    key: str = ""


class ComposePreviewIn(BaseModel):
    content: str
    servicePath: str = ""  # the folder it runs in: the project name when the file has no `name:`
    name: str = ""  # the job name: the folder is /srv/<slug> when no service path is given


@router.post("/compose/preview")
def preview_compose(body: ComposePreviewIn):
    """The services and containers a compose file would start, for the job form (nothing runs)."""
    if len(body.content) > bundles.MAX_FILE_BYTES:
        raise HTTPException(400, "compose 파일이 너무 커요.")
    folder = body.servicePath.strip().rstrip("/") or f"/srv/{s.app_slug(body.name or 'app')}"
    return bundles.compose_preview(body.content, folder.rsplit("/", 1)[-1])


@router.post("/compose/fetch")
async def fetch_compose(body: ComposeFetchIn, db: Session = Depends(get_db)):
    """Read a compose file from a repo for the job form: the same access the job will use when it runs."""
    me = s.current_member(db)
    if not s.can(me, "job_create") and not s.can(me, "job_edit"):
        raise HTTPException(403, s.NO_PERM)
    url, branch, path = body.url.strip(), body.branch.strip() or "main", body.path.strip()
    if not s.GIT_URL_RE.match(url):
        raise HTTPException(400, "저장소 주소를 확인해 주세요. 예: https://github.com/org/app.git")
    if not s.BRANCH_RE.match(branch):
        raise HTTPException(400, "브랜치 이름을 확인해 주세요. 예: main")
    if not compose_path_ok(path):
        raise HTTPException(400, BAD_COMPOSE_PATH)
    existing = db.scalar(select(m.Repo).where(m.Repo.url == url, m.Repo.branch == branch))
    key, auth = (s.repo_key(db, existing), existing.auth) if existing else s.repo_key_for(db, url, body.key.strip())
    try:
        content, commit = await executor.read_repo_file(executor.git_access("", url, branch, auth, key), branch, path)
    except executor.RepoFileError as e:
        raise HTTPException(400, str(e)) from None
    return {"content": content, "commit": commit}


class HookIn(BaseModel):
    on: bool


@router.put("/jobs/{job_id}/hook", dependencies=[Depends(require("job_edit"))])
def set_hook(job_id: str, body: HookIn, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
             who: m.Member | None = Depends(viewer)):
    """Turn 자동 배포 on or off without opening the job form (e.g. during maintenance)."""
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    if not s.can_edit(me, job) or not s.can(me, "run_protected"):  # Operators and Deployers can't change 자동 배포
        raise HTTPException(403, NO_EDIT)
    if body.on and not job.image and not job.extra_images:
        raise HTTPException(400, "추적하는 이미지가 없어서 자동 배포를 켤 수 없어요.")
    if job.hook != body.on:
        job.hook = body.on
        s.log_act(db, "자동 배포 " + ("켜기" if body.on else "끄기"), job.name, "ok" if body.on else "warn")
        db.commit()
    return job_view(db, job, scope, who)


@router.post("/jobs/{job_id}/hook-hold/clear", dependencies=[Depends(require("job_edit"))])
def clear_hold(job_id: str, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope), who: m.Member | None = Depends(viewer)):
    """다시 켜기: 자동 배포 goes on after a rule held it back, failed versions included. Whoever may switch 자동 배포."""
    me = s.current_member(db)
    job = seen_job(db, job_id, me)
    if not s.can_edit(me, job) or not s.can(me, "run_protected"):
        raise HTTPException(403, NO_EDIT)
    if job.hook_hold:
        job.hook_hold = None
        if e := ops_events.active(db, f"hook.paused:job:{job.id}"):
            ops_events.resolve(db, e)
        s.log_act(db, "자동 배포 다시 켜기", job.name)
        db.commit()
    return job_view(db, job, scope, who)


class RunIn(BaseModel):
    tag: str = "latest"
    groups: list[str] = []
    rollback: bool = False
    extraTags: dict[str, str] = {}  # {VAR: tag} for extra images; missing ones keep their current tag
    upMode: Literal["replace", "some", "down"] | None = None  # 배포 방식 for this one run; None: the job's
    downServices: list[str] | None = None  # the services "some" takes down
    services: list[str] | None = None  # 배포할 서비스: only these start this run; None: all
    repoDigest: str = ""  # the repo files the dialog showed and someone confirmed (repofiles.Sync.digest)


class RepoCheckIn(BaseModel):
    tag: str = "latest"
    extraTags: dict[str, str] = {}


@router.post("/jobs/{job_id}/repo-check", dependencies=[Depends(require("run"))])
async def repo_check(job_id: str, body: RepoCheckIn, db: Session = Depends(get_db)):
    """What a deploy would take from the job's repo: the commit, the files that differ, variables the .env lacks."""
    job = seen_job(db, job_id, s.current_member(db))
    if not repofiles.from_repo(job):
        raise HTTPException(400, "저장소에서 파일을 가져오는 작업이 아니에요.")
    try:
        return (await repofiles.check(db, job, body.tag.strip() or "latest", body.extraTags)).view(job)
    except repofiles.SyncError as e:
        raise HTTPException(400, str(e)) from e


@router.post("/jobs/{job_id}/runs", dependencies=[Depends(require("run"))])
async def run_job(job_id: str, body: RunIn, db: Session = Depends(get_db)):  # async: the runner schedules a task on the event loop
    job = seen_job(db, job_id, s.current_member(db))
    j = job.to_dict()
    tag = body.tag.strip() or "latest"
    if job.image:
        if tag != "latest" and not s.TAG_RE.match(tag):
            raise HTTPException(400, "태그는 영문, 숫자, . _ - 만 쓸 수 있어요. 예: v1.2.0")
        s.ensure_image(db, job.image, tag, pushed="직접 입력")  # a typed tag is remembered on the image
        db.flush()
    else:
        tag = "-"  # nothing to pull; the tag is ignored
    extras = {x["var"]: x for x in job.extra_images or [] if x["var"]}
    for var, t in body.extraTags.items():
        t = t.strip()
        if var not in extras:
            raise HTTPException(400, f"이 작업에 {var} 이미지가 없어요.")
        if t != "latest" and not s.TAG_RE.match(t):
            raise HTTPException(400, f"{var} 태그는 영문, 숫자, . _ - 만 쓸 수 있어요.")
        s.ensure_image(db, extras[var]["ref"], t, pushed="직접 입력")
    db.flush()
    mode, down = composeup.way_of(j, body.upMode, body.downServices)
    if body.upMode in ("some", "down") and mode is None:
        raise HTTPException(400, composeup.CANNOT)
    down = None if down is None else list(dict.fromkeys(down))
    await preflight.gate(db, job, body.groups, tag, body.extraTags)  # what the dialog calls 막힘 stops here too
    trigger = "되돌리기" if body.rollback else "수동 실행"
    me = s.current_member(db)
    email = me.email if me else None
    if repofiles.from_repo(job):  # take the files from the repo now, before anything starts
        try:
            sync = await repofiles.check(db, job, tag, body.extraTags)
        except repofiles.SyncError as e:
            raise HTTPException(400, str(e)) from e
        if job.detect_changes and sync.changes and body.repoDigest != sync.digest:
            raise HTTPException(409, "저장소 파일이 바뀌었어요. 배포 창에서 바뀐 내용을 확인해 주세요.")
        repofiles.apply(db, job, sync)
        j = job.to_dict()
    known = executor.service_names(job.files or [])
    only = composeup.only_of(body.services, known)
    if bad := composeup.problem(job.script, mode, down, known) or composeup.only_problem(job.script, only, known):
        raise HTTPException(400, bad)
    if job.protected and not s.can(me, "run_protected"):
        return runner.request_approval(db, j, body.groups, tag, trigger, email, extra_tags=body.extraTags, up_mode=mode, down_services=down,
                                       only_services=only)
    return runner.start_run(db, j, body.groups, tag, trigger, requested_by=email, extra_tags=body.extraTags, up_mode=mode, down_services=down,
                            only_services=only)


class UploadIn(BaseModel):
    """One file or a zip (name + base64 data), or a folder picked in the browser (entries: path + base64 content)."""
    name: str = ""
    data: str = ""  # base64
    entries: list[FileIn] | None = None


@router.post("/bundles/parse", dependencies=[Depends(require("job_create"))])
def parse_bundle(body: UploadIn):
    """Read an uploaded docker-compose.yaml, zip or folder: the files to keep, .env variables, what was left out, warnings."""
    limit = bundles.MAX_UPLOAD_BYTES * 4 // 3 + 16
    if body.entries is not None:
        if sum(len(e.content) for e in body.entries) > limit:
            raise HTTPException(400, "폴더가 너무 커요. 모두 합쳐 5MB까지 올릴 수 있어요.")
        return bundles.parse_folder([(e.path, _b64(e.content)) for e in body.entries])
    if len(body.data) > limit:
        raise HTTPException(400, "파일이 너무 커요. 5MB까지 올릴 수 있어요.")
    return bundles.parse_upload(body.name, _b64(body.data))


class PlaybookUploadIn(BaseModel):
    """A zip or one .yml (name + base64 data), or a folder picked in the browser (entries: path + base64 content)."""
    name: str = ""
    data: str = ""
    entries: list[FileIn] | None = None


def _b64(text: str) -> bytes:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as e:
        raise HTTPException(400, "파일을 읽을 수 없어요.") from e


def _inspected(files: list[dict], book: str) -> dict:
    """playinspect.inspect without the names Wharfline or Ansible keep for themselves (saving them is refused)."""
    out = playinspect.inspect(files, book)
    out["vars"] = [v for v in out["vars"] if not reserved_play_var(v["name"], None)]
    return out


@router.post("/playbooks/parse", dependencies=[Depends(require("job_create"))])
def parse_playbook_upload(body: PlaybookUploadIn):
    """Read an uploaded playbook set: the files to keep, what was left out (private keys, .env, binaries), and
    which files are playbooks. The upload is not stored until the job is saved."""
    limit = bundles.MAX_UPLOAD_BYTES * 4 // 3 + 16
    if body.entries is not None:
        if sum(len(e.content) for e in body.entries) > limit:
            raise HTTPException(400, "폴더가 너무 커요. 모두 합쳐 5MB까지 올릴 수 있어요.")
        res = bundles.parse_folder([(e.path, _b64(e.content)) for e in body.entries], playbook=True)
    else:
        if len(body.data) > limit:
            raise HTTPException(400, "파일이 너무 커요. 5MB까지 올릴 수 있어요.")
        res = bundles.parse_upload(body.name, _b64(body.data), playbook=True)
    res.pop("env", None)
    res["playbooks"] = playinspect.playbooks(res["files"])
    return res


class PlaybookInspectIn(BaseModel):
    files: list[FileIn]
    book: str


@router.post("/playbooks/inspect")
def inspect_playbook(body: PlaybookInspectIn, db: Session = Depends(get_db)):
    """What a playbook needs filled in (variables, secrets, sudo), read from the uploaded files."""
    me = s.current_member(db)
    if not s.can(me, "job_create") and not s.can(me, "job_edit"):
        raise HTTPException(403, s.NO_PERM)
    return _inspected([f.model_dump() for f in body.files], body.book.strip())


class PlaybookGitIn(BaseModel):
    url: str
    branch: str = "main"
    key: str = ""


@router.post("/playbooks/git")
async def git_playbooks(body: PlaybookGitIn, db: Session = Depends(get_db)):
    """The playbooks in a Git repo and what each needs, read with the access the job will use when it runs."""
    me = s.current_member(db)
    if not s.can(me, "job_create") and not s.can(me, "job_edit"):
        raise HTTPException(403, s.NO_PERM)
    url, branch = body.url.strip(), body.branch.strip() or "main"
    if not s.GIT_URL_RE.match(url):
        raise HTTPException(400, "저장소 주소를 확인해 주세요. 예: https://github.com/org/ansible.git")
    if not s.BRANCH_RE.match(branch):
        raise HTTPException(400, "브랜치 이름을 확인해 주세요. 예: main")
    existing = db.scalar(select(m.Repo).where(m.Repo.url == url, m.Repo.branch == branch))
    key, auth = (s.repo_key(db, existing), existing.auth) if existing else s.repo_key_for(db, url, body.key.strip())
    try:
        files, commit = await executor.read_repo_files(executor.git_access("", url, branch, auth, key), branch)
    except executor.RepoFileError as e:
        raise HTTPException(400, str(e)) from None
    books = playinspect.playbooks(files)[:30]
    return {"commit": commit, "playbooks": books, "inspect": {b: _inspected(files, b) for b in books}}


class RepoDetectIn(BaseModel):
    url: str
    branch: str = "main"
    key: str = ""
    compose: str = ""  # one of composeFiles from an earlier answer; empty: the likeliest one


@router.post("/repos/detect")
async def detect_repo(body: RepoDetectIn, db: Session = Depends(get_db)):
    """A draft of a file + script job from what a Git repo holds (compose file, Kubernetes yaml…). Rules only;
    read with the access the job form gives, nothing is kept or saved."""
    me = s.current_member(db)
    if not s.can(me, "job_create"):
        raise HTTPException(403, s.NO_PERM)
    url, branch = body.url.strip(), body.branch.strip() or "main"
    if not s.GIT_URL_RE.match(url):
        raise HTTPException(400, "저장소 주소를 확인해 주세요. 예: https://github.com/org/app.git")
    if not s.BRANCH_RE.match(branch):
        raise HTTPException(400, "브랜치 이름을 확인해 주세요. 예: main")
    existing = db.scalar(select(m.Repo).where(m.Repo.url == url, m.Repo.branch == branch))
    key, auth = (s.repo_key(db, existing), existing.auth) if existing else s.repo_key_for(db, url, body.key.strip())
    try:
        files, commit = await executor.read_repo_files(executor.git_access("", url, branch, auth, key), branch)
    except executor.RepoFileError as e:
        raise HTTPException(400, str(e)) from None
    return {"commit": commit, **repodetect.detect(files, url, body.compose.strip() or None)}


@router.get("/jobs/{job_id}/files")
def job_files(job_id: str, ver: int | None = None, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The job's file bundle with contents: the current one, or an earlier version (?ver=3)."""
    job = seen_job(db, job_id, who)
    files = job.files or []
    if ver is not None and ver != job.files_ver:
        v = db.scalar(select(m.JobFileVersion).where(m.JobFileVersion.job_id == job_id, m.JobFileVersion.ver == ver))
        if not v:
            raise HTTPException(404, f"파일 v{ver} 기록이 없어요. 오래된 기록은 {MAX_FILE_VERSIONS}개까지만 남아요.")
        files = v.files
    return [{"path": f["path"], "content": f["content"], "size": len(f["content"].encode()),
             "warnings": [w["message"] for w in bundles.risky_warnings(f["path"], f["content"])]} for f in files]


@router.get("/jobs/{job_id}/builds")
def job_builds(job_id: str, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
               who: m.Member | None = Depends(viewer)):
    """The current CI build of every tracked image (githooks.current_build): {"": main image's, VAR: an extra image's} (null when none)."""
    job = seen_job(db, job_id, who)
    refs = ([("", job.image)] if job.image else []) + [(x["var"] or x["ref"], x["ref"]) for x in job.extra_images or []]
    out = {}
    for var, ref in refs:
        out[var] = githooks.image_build(db, job, ref, scope)
    if job.build_repos:
        out[""] = githooks.job_build(db, job, scope)  # rows that name no image stand for the main one
    return out


@router.get("/jobs/{job_id}/images")
def job_images(job_id: str, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
               who: m.Member | None = Depends(viewer)):
    """이미지 빌드 on the job page: each image the job follows, the tags Wharfline collected (newest first, each with the
    build that pushed it when known) and the image's recent CI builds. Builds only from repos the viewer may see."""
    job = seen_job(db, job_id, who)
    items = ([{"ref": job.image, "var": "", "tagNow": job.tag_now, "literal": None}] if job.image else []) + [
        {"ref": x["ref"], "var": x.get("var") or "", "tagNow": x.get("tagNow") or "-", "literal": x.get("literal")}
        for x in job.extra_images or []]
    out: list[dict] = []
    for r in job.build_repos or []:  # repos tied to no image have a tab of their own
        if not r["images"]:
            out.append({"ref": f"{r['url'] or r['repo']}@{r['branch'] or ''}", "name": r["repo"], "var": "", "tagNow": job.tag_now, "literal": None,
                        "repo": True, "branch": r["branch"], "linked": True, "tags": [],
                        "builds": githooks.repo_builds(db, r, 20, scope)})
    for it in items:
        if any(o["ref"] == it["ref"] for o in out):
            continue  # images sharing a variable, or the main image listed again
        img = db.get(m.Image, it["ref"])
        builds = githooks.image_builds(db, job, it["ref"], limit=20, scope=scope)
        by_tag: dict[str, dict] = {}
        for b in builds:  # newest first: the first build with a tag is the one that pushed it
            if b.get("tag"):
                by_tag.setdefault(b["tag"], b)
        # Sample tags carry a placeholder time (1e9 − n): no time rather than a date in 2001.
        tags = [{"name": t.name, "digest": t.digest, "pushedAt": t.pushed_at if t.pushed_at and t.pushed_at > 1.5e9 else None,
                 "build": by_tag.get(t.name)} for t in (img.tags if img else [])[:50]]
        out.append({**it, "linked": bool(buildrepos.rows_for(job.build_repos, it["ref"])), "tags": tags, "builds": builds})
    return out


@router.get("/jobs/{job_id}/files/history")
def job_files_history(job_id: str, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """Every saved version of the job's files, newest first: who, when, what changed."""
    seen_job(db, job_id, who)
    rows = db.scalars(select(m.JobFileVersion).where(m.JobFileVersion.job_id == job_id).order_by(m.JobFileVersion.ver.desc()))
    return [v.summary() for v in rows]


@router.get("/runs")
def list_runs(job: str | None = None, limit: int | None = Query(None, ge=1, le=1000), db: Session = Depends(get_db),
              who: m.Member | None = Depends(viewer)):
    """Runs of the jobs the viewer may see, newest first. `job`: only that job's runs (its page); `limit`: the newest few."""
    names = member_names(db)
    q = runs_query(db, who).order_by(m.Run.no.desc())
    if job:
        q = q.where(m.Run.job_id == job)
    if limit:
        q = q.limit(limit)
    return [run_view(r, names) for r in db.scalars(q)]


@router.get("/runs/{no}")
def get_run(no: int, db: Session = Depends(get_db), scope: set[str] | None = Depends(build_scope),
            who: m.Member | None = Depends(viewer)):
    rec = seen_run(db, no, who)
    job = db.get(m.Job, rec.job_id)
    base = run_view(rec, member_names(db))
    if job:
        j = job.to_dict()
        base.update(method=runner.method_label(j), playbook=j["playbook"], image=job.image, inventory=deployers.of(j).place(db, j))
        built = githooks.build_for_tag(db, job.build_repos, job.image, rec.tag, scope) if job.image else None
        base["build"] = built.to_dict() if built else None
    if rec.status == "queued":  # not started yet: say what it waits for
        return {**base, "live": False, "events": [], "queue": runner.queue_reason(db, rec)}
    if rec.status in ("approval", "rejected"):  # never started: nothing to show yet
        return {**base, "live": False, "events": []}
    if no in runner.live:
        return {**base, "live": not runner.live[no]["done"], "events": runner.live[no]["events"]}
    if rec.log is not None:
        return {**base, "live": False, "events": rec.log}
    if not job:
        return {**base, "live": False, "steps": [], "events": []}
    steps, events = runner.replay_events(db, rec, job.to_dict())
    return {**base, "steps": steps, "live": False, "events": events}


@router.get("/runs/{no}/services")
def run_services(no: int, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """What became of each service of a compose deploy (app/composestate.py), or null. The logs are not for Viewers."""
    rec = seen_run(db, no, who)
    report = rec.services
    if not report:
        return None
    return {**(report if s.can(who, "run") else composestate.without_logs(report)), "summary": composestate.summary(report)}


def services_of(db: Session, job_id: str, who: m.Member | None) -> tuple[m.Job, list[executor.Target], str, list[str]]:
    """(job, its servers, how to ask them about its services, values to hide)"""
    job = seen_job(db, job_id, who)
    j = job.to_dict()
    if job.deploy_kind != "compose" or not composeup.uses(job.script):
        raise HTTPException(400, "docker compose로 배포하는 작업이 아니에요.")
    inv = db.scalar(select(m.Inventory).where(m.Inventory.name == job.inventory))
    user = job.run_user or (inv.ssh_user if inv else "")
    targets = [executor.Target(h.id, h.name, h.ip, h.port, user, h.grp, None) for h in (inv.hosts if inv else [])
               if (not job.targets or h.grp in job.targets) and not executor.agent_skip(h, user)]
    env = db.scalar(select(m.EnvSet).where(m.EnvSet.name == job.env)) if job.env else None
    variables = runner.script_env({**j, "extraTags": {x["var"]: x.get("tagNow") for x in job.extra_images or [] if x.get("var") and x.get("tagNow") not in (None, "", "-")}},
                                  job.tag_now, bool(env))
    app = s.app_slug(job.name)
    return job, targets, composestate.where(j, variables, variables["SERVICE_PATH"], app), [v for _, v in env.get_payload()[0] if len(v) >= 4] if env else []


@router.get("/jobs/{job_id}/services")
async def job_services(job_id: str, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The services of a compose job on its servers right now: {at, servers: [{host, note, services, missing}]}."""
    _, targets, head, _ = services_of(db, job_id, who)
    db.close()  # not held while the servers answer
    away = [t for t in targets if not HUB.online(t.id)]
    servers = await asyncio.gather(*(composestate.look(t, head) for t in targets if t not in away))
    return composestate.without_logs({"at": time.time(), "servers": [*servers, *({"host": t.name, "note": "에이전트가 연결돼 있지 않아서 볼 수 없어요.", "services": [], "missing": []} for t in away)]})


@router.get("/jobs/{job_id}/compose-services")
def job_compose_services(job_id: str, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The services in the job's saved compose file, to pick from: [{name, needs, optional}], or null when it isn't kept here."""
    return bundles.compose_services(seen_job(db, job_id, who).files)


class ComposeFilesIn(BaseModel):
    files: list[FileIn] = []


@router.post("/compose/services")
def files_services(body: ComposeFilesIn):
    """The same for files being typed in the job form (nothing is saved)."""
    if sum(len(f.content or "") for f in body.files) > 4 * bundles.MAX_FILE_BYTES:
        raise HTTPException(400, "파일이 너무 커요.")
    return bundles.compose_services([{"path": f.path, "content": f.content or ""} for f in body.files])


@router.get("/jobs/{job_id}/services/log", dependencies=[Depends(require("run"))])
async def service_log(job_id: str, host: str, container: str, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """The last lines of one container's log, secrets hidden. Like a pod's log (routers/kubernetes.py), not for Viewers."""
    _, targets, head, known = services_of(db, job_id, who)
    db.close()
    t = next((t for t in targets if t.name == host), None)
    if t is None or not HUB.online(t.id):
        raise HTTPException(400, "서버의 에이전트가 연결돼 있지 않아서 로그를 볼 수 없어요.")
    try:
        got = await composestate.one_log(t, head, container, known)
    except AgentError as e:
        raise HTTPException(400, f"서버에 물어보지 못했어요. {e}") from e
    if got is None:
        raise HTTPException(400, "이 컨테이너는 이제 없어요. 새로 뜬 것을 골라 주세요.")
    return got


@router.get("/runs/{no}/artifacts")
def run_artifacts(no: int, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """Files a playbook fetched to its controller during the run (names and sizes only)."""
    seen_run(db, no, who)
    return [a.to_dict() for a in db.scalars(select(m.RunArtifact).where(m.RunArtifact.run_no == no).order_by(m.RunArtifact.id))]


@router.get("/runs/{no}/artifacts/{aid}", dependencies=[Depends(require("resources")), Depends(require_sudo)])
def run_artifact(no: int, aid: int, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    """One fetched file's content (base64). It may hold secrets: Owner/Admin with a fresh password check only."""
    seen_run(db, no, who)
    a = db.get(m.RunArtifact, aid)
    if not a or a.run_no != no:
        raise HTTPException(404, "파일을 찾을 수 없어요.")
    s.log_act(db, "실행 결과 파일 받기", f"#{no} · {a.host} · {a.path}", "warn")
    db.commit()
    return {**a.to_dict(), "data": a.get_secret()}


@router.get("/runs/{no}/stream")
async def stream_run(no: int, since: int = 0, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    seen_run(db, no, who)
    db.close()  # the stream can stay open for minutes; don't hold a connection for it
    if no not in runner.live:
        raise HTTPException(404, "실행 중인 기록이 아니에요.")

    async def gen():
        i = since
        run = runner.live[no]
        while True:
            events = run["events"]
            while i < len(events):
                yield f"data: {json.dumps(events[i], ensure_ascii=False)}\n\n"
                i += 1
            if run["done"]:
                break
            await asyncio.sleep(0.1)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


EVENTS_TICK = 0.5  # how often a stream looks for new notices
EVENTS_KEEPALIVE = 20.0  # a comment line so proxies keep the connection and a closed tab is noticed


@router.get("/events")
async def stream_events(request: Request, since: int | None = None):
    """Change notices for open pages: `data: {"seq": n, "topics": ["jobs", …]}` when a webhook, run or edit changes
    data. Pages refetch through the normal API. The first message gives the current number; a page that reconnects
    passes it back as `since` (or EventSource's Last-Event-ID) and hears what it missed."""
    last_id = request.headers.get("last-event-id")
    seq = since if since is not None else int(last_id) if last_id and last_id.isdigit() else None

    async def gen():
        nonlocal seq
        if seq is None:
            seq = events.current()
            yield f"id: {seq}\ndata: {json.dumps({'seq': seq, 'topics': []})}\n\n"
        quiet = 0.0
        while not await request.is_disconnected():
            new, topics = events.since(seq)
            if topics:
                seq = new
                quiet = 0.0
                yield f"id: {seq}\ndata: {json.dumps({'seq': seq, 'topics': sorted(topics)})}\n\n"
            elif quiet >= EVENTS_KEEPALIVE:
                quiet = 0.0
                yield ": keepalive\n\n"
            await asyncio.sleep(EVENTS_TICK)
            quiet += EVENTS_TICK

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/runs/{no}/cancel", dependencies=[Depends(require("run"))])
def cancel(no: int, db: Session = Depends(get_db)):
    rec = seen_run(db, no, s.current_member(db))
    if rec.status == "queued":
        runner.cancel_queued(db, rec, s.actor_name(db))
        return {"ok": True}
    if not runner.cancel_run(no, s.actor_name(db)):
        raise HTTPException(400, "이미 끝난 실행이에요.")
    return {"ok": True}


def pending(db: Session, no: int) -> m.Run:
    rec = db.get(m.Run, no, with_for_update=True)  # two Admins deciding at once: only one wins
    if not rec:
        raise HTTPException(404, NO_RUN)
    if rec.status != "approval":
        raise HTTPException(400, "승인 대기 중인 실행이 아니에요.")
    return rec


@router.post("/runs/{no}/approve", dependencies=[Depends(require("approve"))])
async def approve(no: int, db: Session = Depends(get_db)):  # async: the runner schedules a task on the event loop
    rec = db.get(m.Run, no)
    if rec and rec.status == "approval" and (job := db.get(m.Job, rec.job_id)):  # before the row is locked: it asks registries
        await preflight.gate(db, job, runner.run_groups(db, rec, job.to_dict()), rec.tag, rec.extra_tags, approving=no, code=409)
        db.expire_all()  # read again under the lock: someone may have decided meanwhile
    rec = pending(db, no)
    job = db.get(m.Job, rec.job_id)
    if not job:
        raise HTTPException(400, "작업이 지워져서 실행할 수 없어요.")
    if why := act.approval_problem(db, rec):  # asked by a rule a while ago: does it still fit?
        raise HTTPException(409, f"{why}. 지금은 이 배포를 시작하지 않는 게 좋아요.")
    me = s.current_member(db)
    rec.decided_by, rec.decided_at = me.email, datetime.now(timezone.utc)
    s.log_act(db, "배포 승인", f"{rec.job} #{no} · {rec.tag} · 요청 {rec.by}")
    j = job.to_dict()
    note = f"승인: {me.name} · 요청: {rec.by}"
    ahead = runner.waits_for(db, j)  # another run of the job plays or waits, or every slot is taken
    if ahead is not None:
        return runner.enqueue(db, rec, ahead, note=note)
    return runner.launch(db, rec, j, runner.run_groups(db, rec, j), note=note)


@router.post("/runs/{no}/reject", dependencies=[Depends(require("approve"))])
def reject(no: int, db: Session = Depends(get_db)):
    rec = pending(db, no)
    me = s.current_member(db)
    rec.status, rec.time = "rejected", "방금"
    runner.mark_job(db, rec.job_id, "rejected")
    rec.decided_by, rec.decided_at = me.email, datetime.now(timezone.utc)
    s.log_act(db, "배포 거절", f"{rec.job} #{no} · {rec.tag} · 요청 {rec.by}", "warn")
    db.commit()
    return {"no": no, "status": "rejected"}
