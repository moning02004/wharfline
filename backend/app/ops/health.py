"""Trouble on the servers themselves, from what their agents report once a minute (app/ops/report.py): containers that
are unhealthy, keep restarting or stopped, disks, memory, certificates and SSH host keys. Nothing here changes a server."""

from __future__ import annotations

import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models as m
from .. import store as s
from . import events, report
from .events import Found
from .rules import HEALTH_KINDS as KINDS

if TYPE_CHECKING:
    from .detect import Look

STALE = 300.0  # an older report says nothing about now
TWICE = 2  # one report can catch a container in the middle of something
RESTARTS = 3
CALM = 300.0  # after a deploy its containers get this long to settle
DISK_WARN, DISK_BAD, DISK_OK = 85, 95, 80
MEM_LOW, MEM_OK, MEM_FOR = 10, 15, 300.0
CERT_BAD = 7 * 86400


class Seen:
    """What one kind found: problems, keys to leave alone, and keys that are fine again."""

    def __init__(self) -> None:
        self.found: list[Found] = []
        self.keep: set[str] = set()
        self.well: set[str] = set()


def servers(db: Session, look: Look) -> None:
    from .detect import watched_hosts

    opened = {(e.kind, e.dedup_key[len(e.kind) + 1:]): e.state for e in db.scalars(select(m.OpsEvent).where(m.OpsEvent.kind.in_(KINDS), m.OpsEvent.state != "resolved"))}
    out = {k: Seen() for k in KINDS}
    jobs = Jobs(db, look.now)
    for h in watched_hosts(db):
        info = h.agent_info or {}
        if "health" not in (info.get("caps") or []):
            continue  # can't say, so nothing is claimed
        if look.now - (info.get("healthAt") or 0) > STALE:
            for kind, key in opened:  # not heard from: what was wrong is not over
                if key.startswith(f"host:{h.id}:"):
                    out[kind].keep.add(key)
            continue
        if look.now - (info.get("containersAt") or 0) > STALE:  # Docker doesn't answer
            for kind, key in opened:
                if kind.startswith("container.") and key.startswith(f"host:{h.id}:"):
                    out[kind].keep.add(key)
        else:
            containers(h, info, jobs, out, opened)
        disks(h, info, out)
        memory(h, info, out, opened)
        certs(h, info, look.now, out)
        host_keys(h, info, out)
    for kind, x in out.items():
        close_quietly(db, kind, {f.key for f in x.found} | x.keep | x.well, look.now)
        events.sync(db, kind, x.found, x.keep, now=look.now)


def close_quietly(db: Session, kind: str, known: Iterable[str], now: float) -> None:
    """A problem of something that isn't there any more (the site, the service, the server) is over, but nothing got
    better: "다시 떴어요" would be wrong."""
    keys = {f"{kind}:{k}" for k in known}
    for e in db.scalars(select(m.OpsEvent).where(m.OpsEvent.kind == kind, m.OpsEvent.state != "resolved")).all():
        if e.dedup_key not in keys:
            events.resolve(db, e, now, quiet=True)


# ---------- containers ----------

class Jobs:
    """Which job a container belongs to, and whether that job is being deployed."""

    def __init__(self, db: Session, now: float):
        self.db, self.now = db, now
        self.jobs = [(j, j.service_path or f"/srv/{s.app_slug(j.name)}", s.app_slug(j.name)) for j in db.scalars(select(m.Job).order_by(m.Job.ord))]
        self.busy = set(db.scalars(select(m.Run.job_id).where((m.Run.status == "run") | (m.Run.finished_at > now - CALM))))

    def of(self, h: m.Host, name: str, folder: str) -> m.Job | None:
        for j, path, slug in self.jobs:
            if j.inventory != h.inventory.name or (j.targets and h.grp not in j.targets):
                continue
            if (folder and folder.rstrip("/") == path.rstrip("/")) or (not folder and name == slug):
                return j
        return None

    def deployed_since(self, job: m.Job, at: float) -> bool:
        """Did a deploy of the job end well after this? Then what is missing was taken out by it."""
        return bool(self.db.scalar(select(m.Run.no).where(m.Run.job_id == job.id, m.Run.status == "ok", m.Run.finished_at >= at).limit(1)))


def containers(h: m.Host, info: dict[str, Any], jobs: Jobs, out: dict[str, Seen], opened: dict[tuple[str, str], str]) -> None:
    trend = info.get("trend") or {}
    boxes, now_up = trend.get("containers") or {}, {c["name"]: c for c in info.get("containers") or []}

    def add(kind: str, key: str, job: m.Job | None, title: str, text: str, over: str, **detail: Any) -> None:
        if job and job.id in jobs.busy:
            out[kind].keep.add(key)  # wait for the deploy to settle
            return
        out[kind].found.append(Found(kind, key, title, " · ".join(x for x in (h.name, text) if x), "bad", job_id=job.id if job else None, host_id=h.id,
                                     detail={"over": over, **detail}))

    for name, t in boxes.items():
        key, job = f"host:{h.id}:{name}", jobs.of(h, name, (now_up.get(name) or {}).get("dir", ""))
        if t["bad"] >= TWICE:
            add("container.unhealthy", key, job, f"{name} 헬스체크가 계속 실패해요", "컨테이너는 떠 있어요", f"{name} 헬스체크가 다시 통과해요")
        elif t["bad"]:
            out["container.unhealthy"].keep.add(key)
        else:
            out["container.unhealthy"].well.add(key)
        rise = t["seen"][-1][1] - t["seen"][0][1]
        if rise >= RESTARTS:
            why = "메모리가 부족해서 종료됐어요" if t["oom"] else f"종료 코드 {t['exit']}" if t["exit"] else ""
            add("container.restarting", key, job, f"{name} 컨테이너가 계속 재시작돼요", " · ".join(x for x in (f"10분 동안 {rise}번", why) if x), f"{name} 컨테이너가 더는 재시작되지 않아요",
                restarts=rise, exitCode=t["exit"], oom=t["oom"])
        elif rise:
            out["container.restarting"].keep.add(key)
        else:
            out["container.restarting"].well.add(key)

    for name, v in (trend.get("services") or {}).items():
        key, job = f"host:{h.id}:{name}", jobs.of(h, name, v["dir"])
        if not v["off"]:
            out["container.down"].well.add(key)
            continue
        if v["how"] == "gone":  # removed: only a deployed service is missed, and only if a deploy didn't take it out
            if not job or v["up"] < TWICE or jobs.deployed_since(job, v["seen"]):
                continue
        elif not v["up"] and ("container.down", key) not in opened:
            continue  # it was off already when Wharfline first looked
        if v["off"] < TWICE:
            out["container.down"].keep.add(key)
            continue
        why = {"gone": "컨테이너가 없어졌어요", "oom": "메모리가 부족해서 종료됐어요"}.get(v["how"]) or (f"종료 코드 {v['how'][5:]}" if v["how"].startswith("exit:") else "멈춰 있어요")
        add("container.down", key, job, f"{v['name']} 컨테이너가 꺼졌어요", why, f"{v['name']} 컨테이너가 다시 떴어요", how=v["how"])


# ---------- the server ----------

def size(n: float) -> str:
    return f"{n / 2**30:.1f}GB" if n >= 2**30 else f"{n / 2**20:.0f}MB"


def disks(h: m.Host, info: dict[str, Any], out: dict[str, Seen]) -> None:
    for d in info.get("disk") or []:
        key, used = f"host:{h.id}:{d['path']}", 100 - d["free"] * 100 / d["total"]
        if used >= DISK_WARN:
            out["host.disk"].found.append(Found("host.disk", key, f"{h.name} 디스크가 부족해요", f"{d['path']} · {int(used)}% 사용 · 남은 공간 {size(d['free'])}",
                                                "bad" if used >= DISK_BAD else "warn", host_id=h.id, detail={"over": f"{h.name} 디스크에 여유가 생겼어요", "path": d["path"]}))
        elif used >= DISK_OK:
            out["host.disk"].keep.add(key)
        else:
            out["host.disk"].well.add(key)


def memory(h: m.Host, info: dict[str, Any], out: dict[str, Seen], opened: dict[tuple[str, str], str]) -> None:
    mem, key = info.get("mem") or {}, f"host:{h.id}:mem"
    if not mem:
        return
    free = mem["free"] * 100 / mem["total"]
    if free < MEM_LOW:
        out["host.memory"].found.append(Found("host.memory", key, f"{h.name} 메모리가 부족해요", f"남은 메모리 {size(mem['free'])} / {size(mem['total'])}", host_id=h.id, hold=MEM_FOR,
                                              detail={"over": f"{h.name} 메모리에 여유가 생겼어요"}))
    elif free <= MEM_OK and opened.get(("host.memory", key)) == "open":
        out["host.memory"].keep.add(key)
    else:
        out["host.memory"].well.add(key)


def certs(h: m.Host, info: dict[str, Any], now: float, out: dict[str, Seen]) -> None:
    """certbot renews at a third of the lifetime left; past a quarter that has been failing for a while. Relative,
    because lifetimes differ from one certificate to the next."""
    for c in info.get("certs") or []:
        key, life, left = f"host:{h.id}:{c['domain']}", c["until"] - c["from"], c["until"] - now
        if left * 4 >= life:
            out["cert.expiring"].well.add(key)
            continue
        day = time.strftime("%Y-%m-%d", time.localtime(c["until"]))
        text = f"{h.name} · {day}에 끝났어요" if left <= 0 else f"{h.name} · {day}에 끝나요 · {int(left // 86400)}일 남음" if left >= 86400 else f"{h.name} · 하루도 안 남았어요"
        bad = left <= 0 or (left < CERT_BAD and life >= 4 * CERT_BAD)
        out["cert.expiring"].found.append(Found("cert.expiring", key, f"{c['domain']} 인증서가 갱신되지 않아요", text, "bad" if bad else "warn", host_id=h.id,
                                                detail={"over": f"{c['domain']} 인증서가 갱신됐어요", "until": c["until"]}))


def host_keys(h: m.Host, info: dict[str, Any], out: dict[str, Seen]) -> None:
    if info.get("hostKeys") and report.keys_changed(info.get("hostKeysOk") or {}, info["hostKeys"]):
        out["host.key_changed"].found.append(Found("host.key_changed", f"host:{h.id}:keys", f"{h.name} 호스트 키가 바뀌었어요",
                                                   "서버를 다시 설치했거나 디스크를 복제했을 수 있어요 · 배포는 그대로 돼요", "bad", host_id=h.id))
