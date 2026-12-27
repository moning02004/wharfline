"""What is wrong now? Each detector reads the database and makes the open events of its kinds match (events.sync).
Nothing here acts; the callers commit after each one."""

from __future__ import annotations

import hashlib
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import autodeploy, buildrepos, githooks, notify, runner
from .. import models as m
from . import clusters, events, health, hold, rules
from .events import Found

START_GRACE = 180.0  # after a start the agents need a moment to come back: nothing new is opened about them
QUIET = 75.0  # an agent polls every 25 s; silent for this long, something is off
SLOW_FLOOR, SLOW_UNKNOWN, SLOW_SAMPLES = 300.0, 900.0, 5
BACKFILL = 86400.0
APPROVAL_FORGOTTEN = 7 * 86400.0  # an approval this old isn't worth another word
NOTIFY_FAILS = 3


@dataclass
class Look:
    """One round: when, and since when this process runs."""

    now: float
    started: float = 0.0
    pending: set[str] = field(default_factory=lambda: set(runner.pending))  # jobs whose auto-deploy is about to start

    @property
    def settling(self) -> bool:
        return self.now - self.started < START_GRACE


def minutes(sec: float) -> str:
    n = max(1, int(sec // 60))
    return f"{n}분" if n < 120 else f"{n // 60}시간" if n < 2880 else f"{n // 1440}일"


def watched_hosts(db: Session) -> list[m.Host]:
    """Servers with a real agent that has connected."""
    return [h for h in db.scalars(select(m.Host).where(m.Host.agent_id.is_not(None), m.Host.agent_seen.is_not(None)).order_by(m.Host.id))
            if h.status != "pending" and h.agent_version != "simulated"]


# ---------- servers ----------

def hosts_offline(db: Session, look: Look) -> None:
    limit = rules.get(db, "notify_host_offline").params["minutes"] * 60
    hosts = watched_hosts(db)
    quiet = {h.id: look.now - (h.agent_seen or 0) for h in hosts}
    opened = set(db.scalars(select(m.OpsEvent.dedup_key).where(m.OpsEvent.kind.in_(("host.offline", "system.network")), m.OpsEvent.state != "resolved")))
    silent, over = [h for h in hosts if quiet[h.id] > QUIET], [h for h in hosts if quiet[h.id] > limit]
    # Most of them at once: the network or Wharfline's own address, not that many servers.
    together = len(hosts) >= 2 and len(silent) * 2 > len(hosts) and bool(over)

    net = []
    if together and (not look.settling or "system.network:all" in opened):
        net.append(Found("system.network", "all", f"서버 {len(silent)}대가 한꺼번에 끊겼어요",
                         f"전체 {len(hosts)}대 중 {', '.join(h.name for h in silent[:5])}{' 외' if len(silent) > 5 else ''} · 네트워크나 Wharfline 주소를 확인해 주세요",
                         "bad", detail={"hosts": [h.name for h in silent]}))
    events.sync(db, "system.network", net, now=look.now)

    found, keep = [], []
    for h in hosts:
        known = f"host.offline:host:{h.id}" in opened
        if quiet[h.id] <= QUIET:
            continue  # back
        if quiet[h.id] > limit and (known or not (look.settling or together)):
            found.append(Found("host.offline", f"host:{h.id}", f"{h.name} 연결 끊김", f"{h.inventory.name} · {h.ip or '-'} · {minutes(quiet[h.id])} 전 마지막 연결",
                               "bad", host_id=h.id, detail={"seen": h.agent_seen, "limit": limit}))
        else:
            keep.append(f"host:{h.id}")
    events.sync(db, "host.offline", found, keep, now=look.now)


# ---------- deploys ----------

def usual(db: Session, job_id: str) -> tuple[float, int]:
    """(median seconds of the job's last successful runs, how many of them)"""
    took = [b - a for a, b in db.execute(select(m.Run.started_at, m.Run.finished_at).where(
        m.Run.job_id == job_id, m.Run.status == "ok", m.Run.started_at.is_not(None), m.Run.finished_at.is_not(None))
        .order_by(m.Run.no.desc()).limit(10)) if b > a]
    return (statistics.median(took) if took else 0.0), len(took)


def deploys_slow(db: Session, look: Look) -> None:
    factor = rules.get(db, "notify_deploy_stuck").params["factor"]
    found = []
    for r in db.scalars(select(m.Run).where(m.Run.status == "run", m.Run.started_at.is_not(None))):
        mid, n = usual(db, r.job_id or "")
        limit = max(SLOW_FLOOR, mid * factor) if n >= SLOW_SAMPLES else SLOW_UNKNOWN
        took = look.now - (r.started_at or look.now)
        if took > limit:
            text = f"#{r.no} · {minutes(took)}째 배포 중" + (f" · 평소에는 {runner.fmt_duration(mid)}" if n >= SLOW_SAMPLES else "")
            found.append(Found("deploy.slow", f"run:{r.no}", f"{r.job} 배포가 오래 걸려요", text, job_id=r.job_id, run_no=r.no,
                               detail={"limit": limit, "usual": mid, "samples": n}))
    events.sync(db, "deploy.slow", found, now=look.now)


def deploys_stuck(db: Session, look: Look) -> None:
    p, since = rules.get(db, "notify_deploy_stuck").params, rules.since(db, look.now)
    found = []
    for r in db.scalars(select(m.Run).where(m.Run.status.in_(("queued", "approval")), m.Run.started_at >= since)):
        waited = look.now - r.started_at
        if r.status == "queued" and waited > p["queueMinutes"] * 60:
            title = f"{r.job} 배포가 시작되지 못하고 있어요"
        elif r.status == "approval" and r.ops_action_id is None and p["approvalMinutes"] * 60 < waited < APPROVAL_FORGOTTEN:
            title = f"{r.job} 배포가 승인을 기다려요"
        else:
            continue
        found.append(Found("deploy.stuck", f"run:{r.no}", title, f"#{r.no} · {r.tag if r.tag != '-' else r.target} · {minutes(waited)}째 대기",
                           job_id=r.job_id, run_no=r.no, detail={"status": r.status}))
    events.sync(db, "deploy.stuck", found, now=look.now)


def failed_missed(db: Session, look: Look) -> None:
    """Failed runs without an event (it could not be written when they ended)."""
    noted = select(m.OpsEvent.run_no).where(m.OpsEvent.kind.in_(("deploy.failed", "deploy.interrupted")), m.OpsEvent.run_no.is_not(None))
    after = max(look.now - BACKFILL, rules.since(db, look.now))
    for r in db.scalars(select(m.Run).where(m.Run.status == "bad", m.Run.finished_at >= after, m.Run.no.not_in(noted)).order_by(m.Run.no)).all():
        if not db.scalar(select(m.Run.no).where(m.Run.job_id == r.job_id, m.Run.no > r.no, m.Run.status == "ok").limit(1)):
            events.report(db, events.failed(r), look.now)


def images_missed(db: Session, look: Look) -> None:
    wait, since = rules.get(db, "notify_deploy_stuck").params["missedMinutes"] * 60, rules.since(db, look.now)
    found, keep = [], []
    for job in db.scalars(select(m.Job).where(m.Job.hook.is_(True))).all():
        after = max(since, job.hook_at or 0)
        for ref in buildrepos.refs_of(job.image, job.extra_images):
            tags = db.scalars(select(m.ImageTag).where(m.ImageTag.image_ref == ref, m.ImageTag.pushed == githooks.PUSHED,
                                                              m.ImageTag.pushed_at > after).order_by(m.ImageTag.pushed_at.desc()).limit(20))
            for t in tags:  # the newest one this job should have
                if githooks.tag_matches(job.hook_rule or "v", t.name) and hold.reason(job, [(ref, t.name)]):
                    break  # held back on purpose; an older one must not go out instead
                due, built = autodeploy.expected(db, job, ref, t.name)
                if not due:
                    continue
                key = f"{job.id}:{hashlib.sha1(ref.encode()).hexdigest()[:10]}:{t.name}"
                ready = max(t.pushed_at, built.updated_at if built and buildrepos.deploys_on_build(job.build_repos, ref) else 0)
                if not went_out(db, job, ref, t.name, t.pushed_at):
                    if job.id in look.pending:
                        keep.append(key)
                    elif look.now - ready > wait + (job.auto_delay or runner.AUTO_DELAY):
                        found.append(Found("image.missed", key, f"{job.name}에 새 이미지가 배포되지 않았어요",
                                           f"{ref.rsplit('/', 1)[-1]}:{t.name} · {minutes(look.now - t.pushed_at)} 전에 올라왔어요", job_id=job.id,
                                           detail={"ref": ref, "tag": t.name, "pushedAt": t.pushed_at, "build": built.id if built else None}))
                break
    events.sync(db, "image.missed", found, keep, now=look.now)


def went_out(db: Session, job: m.Job, ref: str, tag: str, pushed_at: float) -> bool:
    """Did anything since the push take care of this tag: a run with it (however it ended), or a person deploying the job?"""
    main, extra = autodeploy.tags_for(job, ref, tag)
    if (main and job.tag_now == tag) or (extra and all(x.get("tagNow") == tag for x in job.extra_images or [] if x.get("var") in extra)):
        return True
    for r in db.scalars(select(m.Run).where(m.Run.job_id == job.id, m.Run.started_at >= pushed_at, m.Run.status != "rejected")):
        if r.origin in ("manual", "rollback") or (not main and not extra):
            return True
        if (main and r.tag == tag) or (extra and all((r.extra_tags or {}).get(k) == v for k, v in extra.items())):
            return True
    return False


# ---------- Wharfline itself ----------

def notify_failing(db: Session, look: Look) -> None:
    cfg, state = notify.config(db), notify.status(db)
    found = []
    for ch in notify.CHANNELS:
        st = state.get(ch) or {}
        if cfg[ch]["on"] and int(st.get("fails") or 0) >= NOTIFY_FAILS:
            found.append(Found("notify.failing", ch, f"{ch} 알림이 계속 전송되지 않아요", f"{st['fails']}번 연속 실패 · {st.get('error') or ''}"[:300], "bad",
                               detail={"channel": ch}))
    events.sync(db, "notify.failing", found, now=look.now)


def gone(db: Session, look: Look) -> None:
    """Problems of jobs that were deleted are over."""
    jobs = select(m.Job.id)
    for e in db.scalars(select(m.OpsEvent).where(m.OpsEvent.state != "resolved", m.OpsEvent.job_id.is_not(None), m.OpsEvent.job_id.not_in(jobs))).all():
        events.resolve(db, e, look.now)


DETECTORS: tuple[Callable[[Session, Look], None], ...] = (hosts_offline, clusters.offline, deploys_slow, deploys_stuck, failed_missed, images_missed, health.servers, notify_failing, gone)


def frozen(db: Session) -> bool:
    """Most servers are out of reach: nothing is tried on them until that is over."""
    return bool(db.scalar(select(func.count()).select_from(m.OpsEvent).where(m.OpsEvent.kind == "system.network", m.OpsEvent.state != "resolved")))
