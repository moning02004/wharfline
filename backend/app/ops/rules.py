"""The built-in rules. People choose off / observe / on and a few numbers; conditions are code, so nothing can be made
to run a command or skip a check from the settings."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from .. import models as m
from .. import store as s

SETTING = "ops"
MODES = ("off", "observe", "on")
MODE_LABEL = {"off": "끔", "observe": "관찰", "on": "켬"}


@dataclass(frozen=True)
class Param:
    label: str
    default: int
    low: int
    high: int
    unit: str


@dataclass(frozen=True)
class Rule:
    key: str
    group: str  # notify (tells) | act (does something)
    title: str
    desc: str
    mode: str  # what it starts as
    summary: str  # one line with its numbers, {name} for a param
    params: dict[str, Param] = field(default_factory=dict)
    kinds: tuple[str, ...] = ()  # events it answers
    sudo: bool = False  # turning it on needs a fresh password check

    @property
    def modes(self) -> tuple[str, ...]:
        return MODES if self.group == "act" else ("off", "on")


RULES: dict[str, Rule] = {r.key: r for r in (
    Rule("notify_host_offline", "notify", "서버가 끊기면 알리기", "에이전트 연결이 끊긴 채 시간이 지나면 알려요. 다시 연결되면 한 번 더 알려요.", "on",
         "{minutes}분 넘게 연결이 없을 때",
         {"minutes": Param("이만큼 연결이 없으면", 3, 2, 60, "분")}, ("host.offline", "system.network")),
    Rule("notify_deploy_stuck", "notify", "배포가 멈춘 듯하면 알리기", "평소보다 오래 걸리거나, 중간에 끊기거나, 기다리기만 하거나, 새 이미지가 배포되지 않으면 알려요.", "on",
         "평소보다 {factor}배 넘게 걸리거나, 끊기거나, 시작되지 않을 때",
         {"factor": Param("평소보다 이만큼 오래 걸리면", 3, 2, 10, "배"), "queueMinutes": Param("순서를 이만큼 기다리면", 30, 5, 240, "분"),
          "approvalMinutes": Param("승인을 이만큼 기다리면", 60, 10, 1440, "분"), "missedMinutes": Param("새 이미지가 이만큼 배포되지 않으면", 10, 5, 240, "분")},
         ("deploy.slow", "deploy.stuck", "deploy.interrupted", "image.missed")),
    Rule("notify_ops", "notify", "알림이나 자동 대응에 문제가 생기면 알리기", "알림이 계속 전송되지 않거나 자동 대응이 실패하면, 되는 채널로 알려요.", "on",
         "알림이 3번 연속 전송되지 않을 때",
         {}, ("notify.failing",)),
)}


@dataclass
class Setup:
    """A rule as it runs now."""

    rule: Rule
    mode: str
    params: dict[str, int]
    version: int
    updated_by: str | None = None
    updated_at: float | None = None

    def view(self) -> dict[str, Any]:
        r = self.rule
        return {"key": r.key, "group": r.group, "title": r.title, "desc": r.desc, "summary": r.summary.format(**self.params), "mode": self.mode, "modes": list(r.modes), "sudo": r.sudo,
                "params": [{"key": k, "label": p.label, "value": self.params[k], "default": p.default, "min": p.low, "max": p.high, "unit": p.unit}
                           for k, p in r.params.items()],
                "updatedBy": self.updated_by, "updatedAt": self.updated_at}


def get(db: Session, key: str) -> Setup:
    r, row = RULES[key], db.get(m.OpsRule, key)
    saved = row.params if row else {}
    params = {k: min(p.high, max(p.low, int(saved.get(k, p.default)))) for k, p in r.params.items()}
    mode = row.mode if row and row.mode in r.modes else r.mode
    return Setup(r, mode, params, row.version if row else 0, row.updated_by if row else None, row.updated_at if row else None)


def save(db: Session, key: str, mode: str, params: dict[str, int], by: str) -> Setup:
    """Raises ValueError with what to tell the person."""
    r = RULES[key]
    if mode not in r.modes:
        raise ValueError("이 규칙에는 없는 상태예요.")
    for k, v in params.items():
        p = r.params.get(k)
        if not p:
            raise ValueError("이 규칙에 없는 값이에요.")
        if not p.low <= v <= p.high:
            raise ValueError(f"{p.label}: {p.low}~{p.high}{p.unit} 사이로 넣어 주세요.")
    before = get(db, key)
    row = db.get(m.OpsRule, key)
    if not row:
        row = m.OpsRule(key=key, mode=mode, params={}, version=0)
        db.add(row)
    row.mode, row.params, row.version = mode, {**before.params, **params}, (row.version or 0) + 1
    row.updated_by, row.updated_at = by, time.time()
    db.flush()
    return get(db, key)


# ---------- the whole thing ----------

def since(db: Session, now: float | None = None) -> float:
    """When this Wharfline first looked for problems: older failures and images are left alone."""
    v = s.get_setting(db, SETTING).get("since")
    if v is None:
        v = time.time() if now is None else now
        s.set_setting(db, SETTING, since=v)
    return float(v)


def forced_off() -> bool:
    """WHARFLINE_OPS_ACTIONS=0: nothing is done by itself, whatever the page says."""
    return os.environ.get("WHARFLINE_OPS_ACTIONS", "1") == "0"


def pause_state(db: Session) -> dict[str, Any] | None:
    """{by, at, reason} while 모두 멈추기 is on."""
    if forced_off():
        return {"by": "서버 설정", "at": None, "reason": "WHARFLINE_OPS_ACTIONS=0"}
    return s.get_setting(db, SETTING).get("paused") or None


def pause(db: Session, by: str, reason: str = "", now: float | None = None) -> None:
    s.set_setting(db, SETTING, paused={"by": by, "at": time.time() if now is None else now, "reason": reason})


def resume(db: Session) -> None:
    s.set_setting(db, SETTING, paused=None)
