"""배포 전 확인: what a deploy would change, and whether it can work, in words anyone can read.

The confirm dialog shows it (routers/easy.py), and the deploy itself asks the same (`gate`): what the dialog calls 막힘
is what stops a deploy, whether it was started by hand, approved, or decided by 자동 대응 (ops/act.py, `judge`). Every check is
{key, label, state: pass | warn | block, reason, todo}; `todo` says what to do about it.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import composestate, deployers, executor, registryclient, runner, services
from . import models as m
from . import store as s
from .agenthub import HUB
from .k8s import look as clusters
from .ops import health, hold, jobconfig

FRESH = 60.0  # an agent heard from this recently is there, also right after Wharfline itself started
AWAY = 300.0  # an agent gone this long won't be back in the half minute a deploy waits for it
NO_ROOM = 200 * 2**20  # less than any image needs
BUILDS_THERE = re.compile(r"docker\s+(image\s+)?build|docker\s+buildx|compose\b[^\n]*\bbuild\b|--build\b")
BUILD_KEY = re.compile(r"^\s+build\s*:", re.M)
NO_SERVER = "배포할 수 있는 서버가 없어요."


def item(key: str, label: str, state: str, reason: str, todo: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "state": state, "reason": reason, "todo": todo}


def short(ref: str) -> str:
    return ref.rsplit("/", 1)[-1]


# ---------- images ----------

@dataclass
class Wanted:
    ref: str
    tag: str
    var: str = ""  # "" for the main image
    why: str = ""  # registryclient.look: "" when the registry has it


def versions(db: Session, job: dict, tag: str, extra: dict[str, str] | None) -> list[Wanted]:
    """The images this deploy pins, with latest already turned into a version (runner.create_run does the same)."""
    main = [Wanted(job["image"], s.resolve_tag(s.image_of(db, job), tag))] if job.get("image") else []
    pinned = runner.pin_extra_tags(db, job, extra)
    return main + [Wanted(x["ref"], pinned[x["var"]], x["var"]) for x in job.get("extraImages") or [] if x.get("var")]


async def look(db: Session, wanted: list[Wanted]) -> None:
    """Ask the registries, all at once, with the saved logins."""
    regs = list(db.scalars(select(m.Registry).order_by(m.Registry.ord)))

    async def one(w: Wanted) -> None:
        reg = s.registry_for(db, w.ref, regs)
        user, pw = (reg.user, reg.get_secret() or "") if reg and reg.has_secret else ("", "")
        w.why = (await asyncio.to_thread(registryclient.look, w.ref, w.tag, user, pw))[1]

    await asyncio.gather(*(one(w) for w in wanted))


def made_there(job: m.Job) -> bool:
    """May the image come from somewhere else than its registry? The servers build it, or a playbook of the member's own does the work.
    A cluster always pulls."""
    if job.deploy_kind == "kubernetes":
        return False
    if job.script is None:
        return job.repo != s.BUILTIN_REPO
    return any(BUILDS_THERE.search(st["run"]) for st in job.script) or any(BUILD_KEY.search(f["content"]) for f in job.files or [])


def images(job: m.Job, wanted: list[Wanted]) -> dict[str, Any] | None:
    label = "이미지가 레지스트리에 있나요"
    if not wanted:
        return None
    names = lambda ws: ", ".join(f"{short(w.ref)}:{w.tag}" for w in ws)  # noqa: E731
    missing, unsure = [w for w in wanted if w.why == "missing"], [w for w in wanted if w.why and w.why != "missing"]
    if missing:
        if made_there(job):
            return item("image", label, "warn", f"레지스트리에는 없어요: {names(missing)}", "서버에서 직접 만드는 이미지라면 괜찮아요. 아니면 버전 이름을 확인해 주세요.")
        return item("image", label, "block", f"레지스트리에 없는 버전이에요: {names(missing)}", "버전 이름이 맞는지, 빌드가 끝났는지 확인하고 다른 버전을 골라 주세요.")
    if unsure:
        denied = any(w.why == "denied" for w in unsure)
        return item("image", label, "warn", f"확인하지 못했어요: {names(unsure)}",
                    "레지스트리 로그인이 필요하거나 없는 이미지일 수 있어요. 리소스 › 이미지 레지스트리에서 로그인을 확인해 주세요." if denied
                    else "레지스트리에 연결되지 않았어요. 배포는 할 수 있지만 이미지를 못 받으면 실패해요.")
    return item("image", label, "pass", f"{names(wanted)} 확인했어요")


# ---------- servers ----------

def targets(db: Session, job: m.Job, groups: list[str]) -> tuple[m.Inventory | None, list[m.Host]]:
    inv = db.scalar(select(m.Inventory).where(m.Inventory.name == job.inventory))
    return inv, [h for h in (inv.hosts if inv else []) if not groups or h.grp in groups]


def here(h: m.Host, now: float) -> bool:
    return executor.simulated() or HUB.online(h.id) or now - (h.agent_seen or 0) < FRESH


def out_of_reach(h: m.Host, user: str) -> str:
    """Why a deploy leaves this server out for good; "" when it goes there."""
    return s.host_skip(h.to_dict()) or ("" if executor.simulated() else executor.agent_skip(h, user))


def servers(job: m.Job, inv: m.Inventory | None, hosts: list[m.Host], now: float) -> dict[str, Any]:
    label = "서버가 배포를 받을 수 있나요"
    if not hosts:
        return item("servers", label, "block", NO_SERVER, "작업 편집에서 배포할 서버 묶음을 골라 주세요.")
    user = job.run_user or inv.ssh_user
    out = {h.name: why for h in hosts if (why := out_of_reach(h, user))}
    if len(out) == len(hosts):
        return item("servers", label, "block", f"{NO_SERVER} {'; '.join(f'{n}: {w}' for n, w in list(out.items())[:3])}", "리소스 › 인벤토리에서 서버 상태를 확인해 주세요.")
    away = [h for h in hosts if h.name not in out and not here(h, now)]
    if len(away) + len(out) == len(hosts) and all(now - (h.agent_seen or 0) > AWAY for h in away):
        return item("servers", label, "block", f"서버가 모두 연결돼 있지 않아요: {', '.join(h.name for h in away[:5])}",
                    "서버가 켜져 있는지, 서버의 wharfline-agent가 돌고 있는지 확인해 주세요. 다시 연결되면 바로 배포할 수 있어요.")
    if away:
        return item("servers", label, "warn", f"{len(hosts)}대 중 {len(away)}대가 연결돼 있지 않아요: {', '.join(h.name for h in away[:5])}",
                    "배포할 때까지 다시 연결되지 않으면, 나머지 서버만 바뀌고 배포는 실패로 끝나요.")
    if out:
        return item("servers", label, "warn", f"{len(hosts)}대 중 {len(out)}대는 빼고 배포해요: {', '.join(list(out)[:5])}", " · ".join(f"{n}: {w}" for n, w in list(out.items())[:3]))
    return item("servers", label, "pass", f"{len(hosts)}대 모두 준비됐어요")


def disk(hosts: list[m.Host], now: float) -> dict[str, Any] | None:
    """Only for servers whose agent reports it, and lately."""
    label, seen = "디스크에 여유가 있나요", []
    for h in hosts:
        info = h.agent_info or {}
        if "health" in (info.get("caps") or []) and now - (info.get("healthAt") or 0) <= health.STALE:
            seen += [(100 - d["free"] * 100 / d["total"], d["free"], h.name) for d in info.get("disk") or [] if d.get("total")]
    if not seen:
        return None
    used, free, name = max(seen)
    text, todo = f"{name} · {int(used)}% 사용 · {health.size(free)} 남음", "안 쓰는 이미지나 로그를 지워 공간을 늘려 주세요."
    if min(f for _, f, _ in seen) < NO_ROOM:
        _, free, name = min(seen, key=lambda x: x[1])
        return item("disk", label, "block", f"{name}에 공간이 거의 없어요 ({health.size(free)} 남음)", f"새 이미지를 받을 수 없어요. {todo}")
    if used >= health.DISK_WARN:
        return item("disk", label, "warn", text, f"배포 중에 가득 찰 수 있어요. {todo}")
    return item("disk", label, "pass", text)


# ---------- a cluster ----------

def cluster(db: Session, job: m.Job, seen: clusters.Seen) -> list[dict[str, Any]]:
    """What takes the place of the servers and their disks for a job that deploys to Kubernetes."""
    label, name = "클러스터에 연결돼 있나요", deployers.of(job).place(db, job.to_dict())
    if seen.away:
        return [item("cluster", label, "block", seen.away, "리소스 › 클러스터에서 연결을 확인하고 연결 테스트를 해 주세요.")]
    if seen.unsure:
        return [item("cluster", label, "warn", f"확인하지 못했어요: {seen.unsure}", "배포는 할 수 있지만 클러스터가 받아 주지 않으면 실패해요.")]
    out, label = [item("cluster", label, "pass", f"{name}에 연결돼 있어요")], "배포할 워크로드가 있나요"
    what = f"{job.kube['kind']} {job.kube['name']}"
    if seen.refused:
        out.append(item("workload", label, "block", seen.refused, "작업 편집에서 네임스페이스와 워크로드를 확인하거나, 클러스터를 관리하는 사람에게 알려 주세요."))
    elif seen.new:
        out.append(item("workload", label, "pass", f"{seen.new}은(는) 아직 없어요. 이번 배포가 새로 만들어요"))
    elif not seen.want:
        out.append(item("workload", label, "warn", f"{what}의 파드 수가 0이에요", "배포해도 뜨는 파드가 없어요. 서비스를 켜려면 파드 수를 늘려 주세요."))
    elif (seen.ready or 0) < seen.want:
        out.append(item("workload", label, "warn", f"{what}의 파드 {seen.want}개 중 {seen.ready or 0}개만 준비돼 있어요", "지금도 문제가 있어요. 새 버전으로 고치는 중이 아니라면 까닭을 먼저 확인해 주세요."))
    else:
        out.append(item("workload", label, "pass", f"{what} · 파드 {seen.want}개가 모두 준비돼 있어요"))
    return out


# ---------- the rest ----------

def settings(db: Session, job: m.Job) -> dict[str, Any] | None:
    """Only when something the job points at is gone."""
    if job.deploy_kind == "kubernetes" and job.kube.get("mode") == "manifest" and job.playbook_repo is None:
        return item("settings", "작업 설정이 맞나요", "block", "이 작업의 저장소가 지워졌어요", "작업 편집에서 저장소를 다시 연결해 주세요.")
    if job.env and not db.scalar(select(m.EnvSet.id).where(m.EnvSet.name == job.env)):
        return item("settings", "작업 설정이 맞나요", "block", f"연결된 환경 변수 세트 {job.env}이(가) 없어요", "작업 편집에서 환경 변수를 다시 골라 주세요.")
    return None


def others(db: Session, job: m.Job, approving: int | None) -> dict[str, Any]:
    label = "먼저 진행 중인 배포가 있나요"
    rows = list(db.execute(select(m.Run.no, m.Run.status, m.Run.tag).where(m.Run.job_id == job.id, m.Run.status.in_(("run", "queued", "approval")), m.Run.no != (approving or 0)).order_by(m.Run.no)))
    moving = [r for r in rows if r.status != "approval"]
    if moving:
        return item("busy", label, "warn", f"#{moving[-1].no} 배포({moving[-1].tag})가 진행 중이에요", "지금 배포하면 그 배포가 끝난 뒤 이어서 시작해요.")
    if rows:
        return item("busy", label, "warn", f"#{rows[-1].no} 배포({rows[-1].tag})가 승인을 기다리고 있어요", "둘 다 승인하면 나중에 승인한 버전이 남아요. 필요 없는 요청은 거절해 주세요.")
    return item("busy", label, "pass", "없어요")


def went_back(job: m.Job, wanted: list[Wanted]) -> dict[str, Any] | None:
    bad = [w for w in wanted if hold.blocked(job, w.ref, w.tag)]
    if not bad:
        return None
    return item("failed", "전에 문제가 있던 버전인가요", "warn", f"{', '.join(f'{short(w.ref)}:{w.tag}' for w in bad)}은(는) 배포에 실패해서 되돌린 버전이에요", "문제를 고친 새 버전인지 확인해 주세요.")


def failed_before(db: Session, job: m.Job, wanted: list[Wanted]) -> dict[str, Any] | None:
    """The main image's version changed servers and failed the last time it went out, here or in another environment.
    Failures that aren't the version's (no connection, a full disk before it began) don't count."""
    main = next((w for w in wanted if not w.var), None)
    if main is None or not job.image:
        return None
    rows = db.execute(select(m.Run.status, m.Run.failure, m.Job).join(m.Job, m.Job.id == m.Run.job_id)
                      .where(m.Job.image == job.image, m.Run.tag == main.tag, m.Run.status.in_(("ok", "bad"))).order_by(m.Run.no.desc()).limit(50))
    last: dict[str, tuple[str, str]] = {}
    for status, failure, j in rows:
        if j.id in last or (status == "bad" and (failure or {}).get("kind") not in ("change", "partial")):
            continue
        last[j.id] = (status, "이 작업" if j.id == job.id else services.env_of(j)[1])
    where = sorted({place for status, place in last.values() if status == "bad"})
    if not where:
        return None
    return item("failed", "전에 문제가 있던 버전인가요", "warn", f"{main.tag} 버전은 {', '.join(where)}에서 배포에 실패했어요", "실패한 까닭을 확인했거나 고친 뒤에 배포해 주세요.")


async def checks(db: Session, job: m.Job, groups: list[str], tag: str, extra: dict[str, str] | None = None, approving: int | None = None) -> list[dict[str, Any]]:
    wanted = versions(db, job.to_dict(), tag, extra)
    if job.deploy_kind != "kubernetes":
        await look(db, wanted)
        return judge(db, job, groups, wanted, approving)
    conn = clusters.conn_of(db, job)
    _, seen = await asyncio.gather(look(db, wanted), asyncio.to_thread(clusters.ask, conn, job.kube))
    return judge(db, job, groups, wanted, approving, seen)


def judge(db: Session, job: m.Job, groups: list[str], wanted: list[Wanted], approving: int | None = None, seen: clusters.Seen | None = None) -> list[dict[str, Any]]:
    """The checks, once the registries (`why` of each wanted image) and the cluster (`seen`) have been asked. Doesn't wait for anything."""
    now = time.time()
    if job.deploy_kind == "kubernetes":
        there = cluster(db, job, seen or clusters.last(db, job))
    else:
        inv, hosts = targets(db, job, groups)
        there = [servers(job, inv, hosts, now), disk(hosts, now)]
    found = [images(job, wanted), *there, others(db, job, approving), settings(db, job), went_back(job, wanted) or failed_before(db, job, wanted)]
    return [x for x in found if x]


async def gate(db: Session, job: m.Job, groups: list[str], tag: str, extra: dict[str, str] | None = None, approving: int | None = None, code: int = 400) -> None:
    """Stop a deploy the dialog would have called 막힘, with the same words."""
    if why := stopped(await checks(db, job, groups, tag, extra, approving)):
        raise HTTPException(code, why)


def stopped(found: list[dict[str, Any]]) -> str:
    """Why the deploy can't start, and what to do about it; "" when it may."""
    stop = next((x for x in found if x["state"] == "block"), None)
    return f"{stop['reason'].rstrip('.')}. {stop['todo']}".strip() if stop else ""


# ---------- what changes ----------

def env_change(db: Session, job: m.Job, then: dict[str, Any] | None, now: dict[str, Any]) -> dict[str, Any]:
    """The .env against the last deploy that worked: names only, never values."""
    if not then:
        return {"state": "unknown" if job.env else "none", "text": "지난 배포 때의 기록이 없어서 비교할 수 없어요" if job.env else "쓰지 않아요", "names": []}
    before = then.get("env") or ""
    if before == now["env"]:
        return {"state": "same" if job.env else "none", "text": "지난 배포와 같아요" if job.env else "쓰지 않아요", "names": []}
    if not now["env"]:
        return {"state": "changed", "text": "지난 배포 때는 썼지만 이번에는 쓰지 않아요", "names": []}
    if not before:
        return {"state": "changed", "text": "이번 배포부터 새로 들어가요", "names": []}
    names: list[str] = []
    old_name, _, ver = before.rpartition(" v")
    env = db.scalar(select(m.EnvSet).where(m.EnvSet.name == job.env))
    if env and old_name == env.name and ver.isdigit():
        old = db.scalar(select(m.EnvVersion).where(m.EnvVersion.env_id == env.id, m.EnvVersion.ver == int(ver)).limit(1))
        if old:
            d = s.diff_vars(old.get_vars(), env.get_vars())
            names = [n for group in d.values() for n in group]
    if old_name != job.env:
        return {"state": "changed", "text": f"다른 세트로 바뀌었어요: {old_name} → {job.env}", "names": []}
    return {"state": "changed", "text": f"지난 배포 뒤로 {len(names)}개가 바뀌었어요" if names else "지난 배포 뒤로 바뀌었어요", "names": names[:20]}


def changes(db: Session, job: m.Job, groups: list[str], tag: str, extra: dict[str, str] | None, me: m.Member | None) -> dict[str, Any]:
    j = job.to_dict()
    now_at = {"": job.tag_now, **{x["var"]: x.get("tagNow") for x in job.extra_images or [] if x.get("var")}}
    rows = [{"name": short(w.ref), "var": w.var, "from": v if (v := now_at.get(w.var)) not in (None, "", "-") else None, "to": w.tag} for w in versions(db, j, tag, extra)]
    last = db.scalar(select(m.Run).where(m.Run.job_id == job.id, m.Run.status == "ok").order_by(m.Run.no.desc()).limit(1))
    then, now = last.config if last else None, jobconfig.of(db, job)
    inv, hosts = targets(db, job, groups)
    user = job.run_user or (inv.ssh_user if inv else "")
    kube = {**{k: job.kube[k] for k in ("namespace", "kind", "name", "container")}, "cluster": deployers.of(job).place(db, j),
            "path": job.kube.get("path", "") if job.kube.get("mode") == "manifest" else "", "repo": job.repo or ""} if job.deploy_kind == "kubernetes" else None
    also = []
    if then and then.get("files") != now["files"]:
        also.append("배포 파일이 지난 배포 뒤로 바뀌었어요")
    if then and then.get("setup") != now["setup"]:
        also.append("작업 설정이 지난 배포 뒤로 바뀌었어요")
    asks = job.protected and not s.can(me, "run_protected")
    return {"versions": rows, "servers": [h.name for h in hosts if not out_of_reach(h, user)], "inventory": job.inventory, "kube": kube, "env": env_change(db, job, then, now), "also": also,
            "approval": {"needed": asks, "protected": job.protected,
                         "text": "Owner나 Admin이 승인하면 시작돼요" if asks else "운영 보호 작업이에요. 승인 권한이 있어서 바로 시작돼요" if job.protected else "승인 없이 바로 시작돼요"},
            "verify": job.verify, "watch": composestate.watch_seconds(j)}
