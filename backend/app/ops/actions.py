"""From events to what is done about them: `evaluate` writes what each rule decides (ops_actions), `send_notices` tells people.

A decision is one row, unique per rule and trigger, so looking twice changes nothing.
"""

from __future__ import annotations

import logging
import os
import socket
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .. import models as m
from .. import notify
from ..ai import advice
from . import act, detect, events, rules

log = logging.getLogger("wharfline.ops")

ME = f"{socket.gethostname()}:{os.getpid()}"[:64]
AGAIN = {"host.offline": 1800.0, "system.network": 1800.0, **{k: 21600.0 for k in rules.HEALTH_KINDS}}  # at most one message about the same thing in this long
RECOVERS = ("host.offline", "system.network", "notify.failing", *(k for k in rules.HEALTH_KINDS if k != "host.key_changed"))  # worth saying when it is over
TRIES, TRY_AFTER, STALE = 3, 60.0, 120.0
NO_CHANNEL = "알림을 받을 곳이 없어요"


def plan(db: Session, setup: rules.Setup, e: m.OpsEvent, action: str, trigger: str, now: float, state: str = "planned", **values: Any) -> m.OpsAction | None:
    """Write a decision; None when it was made before."""
    new_id = db.scalar(insert(m.OpsAction).values(event_id=e.id, rule_key=setup.rule.key, rule_version=setup.version, action=action, trigger_key=trigger[:255],
                                                  state=state, job_id=e.job_id, created_at=now,
                                                  finished_at=None if state in ("planned", "waiting_approval") else now, **values)
                       .on_conflict_do_nothing(index_elements=["rule_key", "action", "trigger_key"]).returning(m.OpsAction.id))
    if new_id is None:
        return None
    events.publish(db)
    return db.get(m.OpsAction, new_id)


# ---------- evaluate ----------

def evaluate(db: Session, now: float) -> int:
    """Let the rules look at every event that changed. Commits after each one."""
    n = 0
    while True:
        e = db.scalar(select(m.OpsEvent).where(m.OpsEvent.needs_eval.is_(True)).order_by(m.OpsEvent.id).limit(1).with_for_update(skip_locked=True))
        if e is None:
            db.rollback()
            return n
        for r in rules.RULES.values():
            if e.kind not in r.kinds:
                continue
            try:
                with db.begin_nested():
                    setup = rules.get(db, r.key)
                    if setup.mode != "off":
                        (notice if r.group == "notify" else act.plan)(db, setup, e, now)
            except Exception:  # noqa: BLE001 - one rule's trouble must not keep the others from looking
                log.exception("rule %s failed on event %s", r.key, e.id)
        e.needs_eval = False
        db.commit()
        n += 1


def notice(db: Session, setup: rules.Setup, e: m.OpsEvent, now: float) -> None:
    if e.state == "resolved":
        told = db.scalar(select(m.OpsAction.id).where(m.OpsAction.event_id == e.id, m.OpsAction.action == "notify", m.OpsAction.state.in_(("ok", "running"))).limit(1))
        if told and e.kind in RECOVERS:
            plan(db, setup, e, "notify", f"event:{e.id}:over", now, snapshot={"phase": "over"})
        return
    if e.state != "open":
        return
    phase = "worse" if e.severity == "bad" and db.scalar(select(m.OpsAction.id).where(
        m.OpsAction.event_id == e.id, m.OpsAction.trigger_key == f"event:{e.id}:open", m.OpsAction.snapshot["severity"].astext != "bad")) else "open"
    last = None
    if phase == "open" and e.kind in AGAIN:
        last = db.scalar(select(m.OpsAction.finished_at).join(m.OpsEvent, m.OpsEvent.id == m.OpsAction.event_id).where(
            m.OpsEvent.dedup_key == e.dedup_key, m.OpsAction.action == "notify", m.OpsAction.state == "ok",
            m.OpsAction.trigger_key.like("%:open")).order_by(m.OpsAction.finished_at.desc()).limit(1))
    later = last + AGAIN[e.kind] if last and last + AGAIN[e.kind] > now else None
    plan(db, setup, e, "notify", f"event:{e.id}:{phase}", now, not_before=later, snapshot={"phase": phase, "severity": e.severity})


# ---------- notices ----------

def message(e: m.OpsEvent, phase: str) -> tuple[str, str, list[str], str]:
    """(notify event, title, lines, page)"""
    path = f"/runs?run={e.run_no}" if e.run_no else "/inventory" if e.host_id or e.kind == "system.network" else "/notify" if e.kind == "notify.failing" else "/ops" if e.kind.startswith("ops.") else f"/jobs/{e.job_id}" if e.job_id else "/"
    if phase == "over":
        title = {"host.offline": e.title.removesuffix(" 연결 끊김") + " 다시 연결됐어요", "system.network": "서버들이 다시 연결됐어요",
                 "notify.failing": e.title.removesuffix(" 알림이 계속 전송되지 않아요") + " 알림이 다시 전송돼요"}.get(e.kind) or (e.detail or {}).get("over") or f"해결됨 · {e.title}"
        lasted = max(0, (e.resolved_at or 0) - (e.opened_at or 0))
        return "recovered", title, [f"{detect.minutes(lasted)} 만이에요"], path
    return "alert" if e.severity == "bad" else "warn", e.title, [(e.detail or {}).get("text", "")], path


def muted(db: Session, e: m.OpsEvent, now: float) -> bool:
    return bool(db.scalar(select(m.OpsEvent.id).where(m.OpsEvent.dedup_key == e.dedup_key, m.OpsEvent.muted_until > now).limit(1)))


def finish(a: m.OpsAction, state: str, reason: str = "", now: float | None = None) -> None:
    a.state, a.reason, a.finished_at = state, reason, time.time() if now is None else now


def send_notices(db: Session, now: float) -> int:
    """Send what is due, one at a time. A notice cut off halfway is sent again: twice is better than never."""
    n = 0
    due = ((m.OpsAction.state == "planned") & ((m.OpsAction.not_before.is_(None)) | (m.OpsAction.not_before <= now))) | (
        (m.OpsAction.state == "running") & (m.OpsAction.started_at < now - STALE))
    while True:
        a = db.scalar(select(m.OpsAction).where(m.OpsAction.action == "notify", due, ~advice.waits(now)).order_by(m.OpsAction.id).limit(1).with_for_update(skip_locked=True))
        if a is None:
            db.rollback()
            return n
        n += 1
        e, phase = db.get(m.OpsEvent, a.event_id), (a.snapshot or {}).get("phase", "open")
        why = ("이미 끝난 일이에요" if e is None or (phase != "over" and e.state == "resolved") else "이 알림은 잠시 꺼 뒀어요" if muted(db, e, now)
               else "규칙이 꺼져 있어요" if rules.get(db, a.rule_key).mode == "off" else "")
        if why:
            finish(a, "skipped", why, now)
            db.commit()
            continue
        a.state, a.started_at, a.claimed_by = "running", now, ME
        db.commit()
        aid, tries = a.id, int((a.snapshot or {}).get("tries") or 0) + 1
        event, title, lines, path = message(e, phase)
        if phase != "over":
            lines.append(advice.told(db, e))
        sent = notify.send_problem(db, event, title, lines, path)
        a = db.get(m.OpsAction, aid, populate_existing=True)
        good = [ch for ch, err in sent.items() if err is None]
        if not sent:
            finish(a, "skipped", NO_CHANNEL, now)
        elif good:
            finish(a, "ok", f"{', '.join(good)}로 보냈어요", now)
        elif tries < TRIES:
            a.state, a.not_before, a.snapshot = "planned", now + TRY_AFTER, {**(a.snapshot or {}), "tries": tries}
        else:
            finish(a, "failed", "모든 채널에서 전송하지 못했어요", now)
        db.commit()
