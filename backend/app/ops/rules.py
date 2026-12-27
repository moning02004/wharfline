"""The built-in rules. People choose off / observe / on and a few numbers; conditions are code, so nothing can be made
to run a command or skip a check from the settings."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .. import models as m
from .. import store as s

SETTING = "ops"
MODES = ("off", "observe", "on")
MODE_LABEL = {"off": "끔", "observe": "관찰", "on": "켬"}


HEALTH_KINDS = ("container.unhealthy", "container.restarting", "container.down", "host.disk", "host.memory", "cert.expiring", "host.key_changed")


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
    warning: str = ""  # what to agree to before turning it on

    @property
    def modes(self) -> tuple[str, ...]:
        return MODES if self.group == "act" else ("off", "on")


RULES: dict[str, Rule] = {r.key: r for r in (
    Rule("notify_host_offline", "notify", "서버가 끊기면 알리기", "에이전트 연결이 끊긴 채 시간이 지나면 알려요. 다시 연결되면 한 번 더 알려요.", "on",
         "{minutes}분 넘게 연결이 없을 때",
         {"minutes": Param("이만큼 연결이 없으면", 3, 2, 60, "분")}, ("host.offline", "system.network", "cluster.offline")),
    Rule("notify_deploy_stuck", "notify", "배포가 멈춘 듯하면 알리기", "평소보다 오래 걸리거나, 중간에 끊기거나, 기다리기만 하거나, 새 이미지가 배포되지 않으면 알려요.", "on",
         "평소보다 {factor}배 넘게 걸리거나, 끊기거나, 시작되지 않을 때",
         {"factor": Param("평소보다 이만큼 오래 걸리면", 3, 2, 10, "배"), "queueMinutes": Param("순서를 이만큼 기다리면", 30, 5, 240, "분"),
          "approvalMinutes": Param("승인을 이만큼 기다리면", 60, 10, 1440, "분"), "missedMinutes": Param("새 이미지가 이만큼 배포되지 않으면", 10, 5, 240, "분")},
         ("deploy.slow", "deploy.stuck", "deploy.interrupted", "image.missed")),
    Rule("notify_host_health", "notify", "서버 상태가 나빠지면 알리기", "컨테이너, 디스크, 메모리, 인증서, 호스트 키를 봐요. 같은 문제는 6시간에 한 번만 알리고, 나아지면 한 번 더 알려요.", "on",
         "컨테이너가 꺼지거나 디스크·메모리가 부족하거나 인증서가 갱신되지 않을 때", {}, HEALTH_KINDS),
    Rule("notify_ops", "notify", "알림이나 자동 대응에 문제가 생기면 알리기", "알림이 계속 전송되지 않거나 자동 대응이 실패하면, 되는 채널로 알려요.", "on",
         "알림 전송이나 자동 대응이 실패했을 때",
         {}, ("notify.failing", "deploy.rollback_failed", "hook.paused", "ops.paused", "ops.unknown")),
    Rule("deploy_missed", "act", "놓친 새 이미지 배포하기", "자동 배포했어야 하는 이미지가 배포되지 않았으면 다시 넣어요. 태그마다 한 번만 해요.", "observe",
         "자동 배포를 켠 작업에서 새 이미지를 놓쳤을 때", {}, ("image.missed",)),
    Rule("retry_before_change", "act", "연결 문제로 실패하면 다시 시도", "서버나 클러스터를 바꾸기 전에 실패했을 때만, 1분 뒤와 5분 뒤에 다시 배포해요.", "observe",
         "최대 {tries}번", {"tries": Param("다시 시도할 횟수", 2, 1, 3, "번")}, ("deploy.failed",), sudo=True),
    Rule("rollback_on_failure", "act", "실패하면 이전 버전으로 되돌리기", "배포 단계에서 실패하면 마지막으로 성공한 버전을 다시 배포해요. 파일이나 .env가 바뀌었으면 승인을 받아요.", "observe",
         "운영 보호 작업은 승인을 받아요", {"perDay": Param("작업마다 하루에", 2, 1, 5, "번까지")}, ("deploy.failed",), sudo=True,
         warning="이미지 버전만 되돌려요. DB 변경은 되돌리지 못해요."),
    Rule("pause_after_failures", "act", "연속 실패하면 자동 배포 멈추기", "같은 작업이 이어서 실패하면 자동 배포를 멈추고 알려요. 작업 화면에서 다시 켤 수 있어요.", "observe",
         "{failures}번 연속 실패했을 때", {"failures": Param("연속 실패", 2, 2, 5, "번")}, ("deploy.failed",)),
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
        return {"key": r.key, "group": r.group, "title": r.title, "desc": r.desc, "summary": r.summary.format(**self.params), "mode": self.mode, "modes": list(r.modes), "sudo": r.sudo, "warning": r.warning,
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
    if v is None:  # the very first look; another instance may be having it too, and then the first to write wins
        db.execute(insert(m.Setting).values(key=SETTING, value={}).on_conflict_do_nothing())
        db.scalar(select(m.Setting).where(m.Setting.key == SETTING).with_for_update().execution_options(populate_existing=True))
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
