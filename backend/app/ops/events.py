"""ops_events: opening a problem, keeping it up to date, ending it. The callers commit."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .. import models as m
from . import failure, hold

log = logging.getLogger("wharfline.ops")

REFRESH = 300.0  # an open problem that hasn't changed is written again this often


@dataclass
class Found:
    """A problem seen now. `hold`: seconds it has to last before it opens."""

    kind: str
    key: str  # what it is about, e.g. "host:12"; the kind is put in front of it
    title: str
    text: str = ""
    severity: str = "warn"
    job_id: str | None = None
    host_id: int | None = None
    run_no: int | None = None
    hold: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def dedup(self) -> str:
        return f"{self.kind}:{self.key}"


def active(db: Session, dedup: str, lock: bool = False) -> m.OpsEvent | None:
    q = select(m.OpsEvent).where(m.OpsEvent.dedup_key == dedup, m.OpsEvent.state != "resolved")
    return db.scalar((q.with_for_update() if lock else q).execution_options(populate_existing=True))


def report(db: Session, f: Found, now: float | None = None) -> m.OpsEvent:
    """Open the problem, or bring its row up to date. Safe when two instances see it at once."""
    now = time.time() if now is None else now
    state = "watching" if f.hold > 0 else "open"
    detail = {**f.detail, "text": f.text}
    new_id = db.scalar(insert(m.OpsEvent).values(
        kind=f.kind, severity=f.severity, dedup_key=f.dedup, state=state, job_id=f.job_id, host_id=f.host_id, run_no=f.run_no,
        title=f.title[:300], detail=detail, count=1, needs_eval=state == "open", first_at=now, last_at=now,
        opened_at=now if state == "open" else None,
    ).on_conflict_do_nothing(index_elements=["dedup_key"], index_where=text("state <> 'resolved'")).returning(m.OpsEvent.id))
    if new_id is not None:
        publish(db)
        return db.get(m.OpsEvent, new_id)
    e = active(db, f.dedup, lock=True)
    if e is None:  # it ended in between: the next look opens it again
        return db.scalar(select(m.OpsEvent).where(m.OpsEvent.dedup_key == f.dedup).order_by(m.OpsEvent.id.desc()).limit(1))
    if e.state == "watching" and now - e.first_at >= f.hold:
        e.state, e.opened_at, e.needs_eval = "open", now, True
    worse = f.severity == "bad" and e.severity != "bad"
    if worse and e.state == "open":
        e.needs_eval = True
    if worse or e.title != f.title or now - e.last_at >= REFRESH or e.needs_eval:
        e.severity, e.title, e.detail, e.last_at, e.count = f.severity, f.title[:300], detail, now, e.count + 1
    return e


def resolve(db: Session, e: m.OpsEvent, now: float | None = None, quiet: bool = False) -> None:
    """The problem is over. `quiet`: nobody is told, because it went away rather than got better."""
    e = db.scalar(select(m.OpsEvent).where(m.OpsEvent.id == e.id).with_for_update().execution_options(populate_existing=True))
    if e is None or e.state == "resolved":
        return
    if e.state == "watching":  # it never lasted long enough to be a problem
        db.delete(e)
        return
    e.state, e.resolved_at, e.needs_eval = "resolved", time.time() if now is None else now, not quiet


def sync(db: Session, kind: str, found: Iterable[Found], keep: Iterable[str] = (), now: float | None = None) -> None:
    """Make the open problems of a kind match what is seen now. `keep`: keys to leave as they are (better, but not
    well yet, or not known now)."""
    seen = set()
    for f in found:
        report(db, f, now)
        seen.add(f.dedup)
    seen |= {f"{kind}:{k}" for k in keep}
    for e in db.scalars(select(m.OpsEvent).where(m.OpsEvent.kind == kind, m.OpsEvent.state != "resolved").order_by(m.OpsEvent.id)).all():
        if e.dedup_key not in seen:
            resolve(db, e, now)


def publish(db: Session) -> None:
    """Rows written with INSERT … ON CONFLICT skip the flush events open pages listen to (app/events.py)."""
    db.info.setdefault("wl_changed", set()).add("ops")


# ---------- runs ----------

ENDS_WITH_SUCCESS = ("deploy.failed", "deploy.interrupted", "deploy.rollback_failed", "hook.paused", "ops.unknown")


def failed(rec: m.Run) -> Found:
    why = failure.text(rec.failure)
    return Found("deploy.failed", f"run:{rec.no}", f"{rec.job} 배포 실패", " · ".join(x for x in (f"#{rec.no}", rec.tag if rec.tag != "-" else "", why) if x),
                 "bad", job_id=rec.job_id, run_no=rec.no, detail={"tag": rec.tag, "failure": rec.failure})


def interrupted(rec: m.Run) -> Found:
    return Found("deploy.interrupted", f"run:{rec.no}", f"{rec.job} 배포가 중간에 끊겼어요",
                 f"#{rec.no} · Wharfline이 다시 시작됐어요. 서버에서는 계속 진행 중일 수 있으니 확인해 주세요.", "bad", job_id=rec.job_id, run_no=rec.no,
                 detail={"tag": rec.tag})


def run_ended(db: Session, rec: m.Run) -> None:
    """Called in the commit that ends a run. A problem here must never keep a run from ending."""
    try:
        with db.begin_nested():
            job = db.get(m.Job, rec.job_id) if rec.job_id else None
            if rec.status == "ok" and rec.origin != "rollback":
                if job and rec.origin == "manual":  # a person got it working: whatever was held back is over
                    job.hook_hold = None
                elif job:
                    hold.unblock(job)
            if rec.status == "ok":  # the job works again
                for e in db.scalars(select(m.OpsEvent).where(m.OpsEvent.job_id == rec.job_id, m.OpsEvent.state != "resolved",
                                                             m.OpsEvent.kind.in_(ENDS_WITH_SUCCESS))).all():
                    if e.kind != "hook.paused" or job is None or not hold.paused(job):
                        resolve(db, e)
            elif rec.status == "bad":
                report(db, failed(rec))
                if rec.origin == "rollback" and job:  # nothing more is tried: a person has to look
                    hold.pause(job, "자동 되돌리기도 실패", time.time())
                    report(db, Found("deploy.rollback_failed", f"job:{job.id}", f"{job.name} 되돌리기도 실패했어요",
                                     f"#{rec.no} · 서버를 직접 확인해 주세요. 자동 배포도 멈췄어요.", "bad", job_id=job.id, run_no=rec.no))
    except Exception:  # noqa: BLE001
        log.exception("could not record the end of run #%s", rec.no)
