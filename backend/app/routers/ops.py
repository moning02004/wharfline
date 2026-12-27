"""자동 대응: what is wrong now, what the rules did about it, and the rules themselves (app/ops)."""

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from .. import models as m
from .. import notify
from .. import store as s
from ..db import get_db
from ..deps import require, require_login, viewer
from ..ops import events, loop, rules

router = APIRouter(prefix="/api/ops", tags=["ops"], dependencies=[Depends(require_login)])

WEEK = 7 * 86400.0
MUTE = 86400.0


def visible(db: Session, who: m.Member | None, e: m.OpsEvent) -> bool:
    """Deploys need the jobs or runs menu and the job itself, servers the inventory menu, the rest the right to see 자동 대응."""
    menus = s.visible_menus(who)
    if e.job_id:
        ids = s.visible_job_ids(db, who)
        return (menus is None or "jobs" in menus or "runs" in menus) and (ids is None or e.job_id in ids)
    if e.host_id or e.kind in ("system.network", "cluster.offline"):
        return menus is None or "inventory" in menus
    return s.can(who, "ops")


def open_events(db: Session, who: m.Member | None) -> list[m.OpsEvent]:
    """What is wrong now, for this viewer: the worst first."""
    rows = db.scalars(select(m.OpsEvent).where(m.OpsEvent.state == "open").order_by(m.OpsEvent.opened_at.desc())).all()
    return sorted((e for e in rows if visible(db, who, e)), key=lambda e: e.severity != "bad")


@router.get("/events")
def events_list(state: str = "open", limit: int = 100, db: Session = Depends(get_db), who: m.Member | None = Depends(viewer)):
    if state == "open":
        return [e.to_dict() for e in open_events(db, who)]
    rows = db.scalars(select(m.OpsEvent).where(m.OpsEvent.state != "watching").order_by(m.OpsEvent.id.desc()).limit(min(500, max(1, limit)))).all()
    return [e.to_dict() for e in rows if visible(db, who, e)]


class MuteIn(BaseModel):
    on: bool = True


@router.post("/events/{event_id}/mute", dependencies=[Depends(require("ops"))])
def mute(event_id: int, body: MuteIn, db: Session = Depends(get_db)):
    """오늘은 그만 알리기: no more messages about this problem for a day, also when it comes back."""
    e = db.get(m.OpsEvent, event_id)
    if not e:
        raise HTTPException(404, "이벤트가 없어요.")
    e.muted_until, e.muted_by = (time.time() + MUTE, s.current_member(db).email) if body.on else (None, None)
    s.log_act(db, "알림 잠시 끄기" if body.on else "알림 다시 켜기", e.title)
    db.commit()
    return e.to_dict()


@router.get("/actions", dependencies=[Depends(require("ops"))])
def actions_list(limit: int = 50, before: int | None = None, rule: str | None = None, group: str | None = None, db: Session = Depends(get_db)):
    """What was done, newest first, each with what it was about. `group`: notify | act."""
    q = select(m.OpsAction, m.OpsEvent).outerjoin(m.OpsEvent, m.OpsEvent.id == m.OpsAction.event_id)
    if before is not None:
        q = q.where(m.OpsAction.id < before)
    if rule:
        q = q.where(m.OpsAction.rule_key == rule)
    if group in ("notify", "act"):
        q = q.where(m.OpsAction.action == "notify" if group == "notify" else m.OpsAction.action != "notify")
    limit = min(200, max(1, limit))
    rows = db.execute(q.order_by(m.OpsAction.id.desc()).limit(limit + 1)).all()
    return {"items": [{**a.to_dict(), "phase": (a.snapshot or {}).get("phase"), "event": e.to_dict() if e else None} for a, e in rows[:limit]],
            "more": len(rows) > limit}


def overview(db: Session) -> dict:
    counts: dict[str, dict[str, int]] = {}
    for key, state, n in db.execute(select(m.OpsAction.rule_key, m.OpsAction.state, func.count()).where(m.OpsAction.created_at > time.time() - WEEK)
                                    .group_by(m.OpsAction.rule_key, m.OpsAction.state)):
        counts.setdefault(key, {})[state] = n
    cfg = notify.config(db)
    views = [{**rules.get(db, k).view(), "week": counts.get(k, {})} for k in rules.RULES]
    for v in views:
        if v["key"] == "rollback_on_failure":  # shown before it is turned on
            v["jobs"] = [{"name": n, "protected": p} for n, p in db.execute(select(m.Job.name, m.Job.protected).where(
                m.Job.rollback.is_(True), (m.Job.image != "") | (func.jsonb_array_length(func.coalesce(m.Job.extra_images, cast([], JSONB))) > 0)).order_by(m.Job.ord))]
    return {"rules": views,
            "paused": rules.pause_state(db), "forcedOff": rules.forced_off(),
            "channels": [ch for ch in notify.CHANNELS if cfg[ch]["on"]], "health": loop.LOOP.health()}


@router.get("/modes")
def modes(db: Session = Depends(get_db)):
    """What the job pages say about 실패 시 되돌리기: is that rule on at all?"""
    return {"rollback": rules.get(db, "rollback_on_failure").mode, "paused": bool(rules.pause_state(db))}


@router.get("/rules", dependencies=[Depends(require("ops"))])
def rules_list(db: Session = Depends(get_db)):
    return overview(db)


class RuleIn(BaseModel):
    mode: str
    params: dict[str, int] = {}


@router.put("/rules/{key}", dependencies=[Depends(require("admin"))])
def rule_save(key: str, body: RuleIn, db: Session = Depends(get_db)):
    if key not in rules.RULES:
        raise HTTPException(404, "규칙이 없어요.")
    before = rules.get(db, key)
    if before.rule.sudo and body.mode == "on" and before.mode != "on" and not s.sudo_active(db):
        raise HTTPException(403, "sudo_required")  # from now on it deploys by itself
    try:
        rules.save(db, key, body.mode, body.params, s.current_member(db).name)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    s.log_act(db, "자동 대응 규칙 변경", f"{before.rule.title} · {rules.MODE_LABEL[before.mode]} → {rules.MODE_LABEL[body.mode]}"
              if before.mode != body.mode else before.rule.title)
    db.commit()
    return overview(db)


@router.post("/pause", dependencies=[Depends(require("ops"))])
def pause(db: Session = Depends(get_db)):
    """Stop acting. Noticing and telling go on; deploys already playing are left alone."""
    if not rules.pause_state(db):
        rules.pause(db, s.current_member(db).name)
        s.log_act(db, "자동 대응 모두 멈춤", "직접 멈춤", "warn")
        db.commit()
    return overview(db)


@router.post("/resume", dependencies=[Depends(require("admin"))])
def resume(db: Session = Depends(get_db)):
    if rules.forced_off():
        raise HTTPException(409, "서버 설정(WHARFLINE_OPS_ACTIONS=0)으로 멈춰 있어서 화면에서는 켤 수 없어요.")
    rules.resume(db)
    if e := events.active(db, "ops.paused:all"):
        events.resolve(db, e)
    s.log_act(db, "자동 대응 다시 켬", "")
    db.commit()
    loop.wake()
    return overview(db)
