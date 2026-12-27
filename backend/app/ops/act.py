"""The rules that do something: try again, go back, deploy a missed image, hold a job's 자동 배포 back.

  plan      a rule takes on an event: one ops_actions row (planned)          in the loop's thread
  claim     take the next one due, ask the registry                          in the loop's thread
  start     look at everything once more and start the run, no await between  on the event loop (runner needs it)
  settle    follow the runs to their end, let old approvals expire           in the loop's thread

A job with 운영 보호 is never deployed by itself: it always becomes an approval request.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import autodeploy, buildrepos, executor, preflight, runner
from .. import models as m
from .. import store as s
from ..agenthub import HUB
from ..db import SessionLocal
from . import actions, detect, events, failure, hold, jobconfig, rules
from .events import Found

log = logging.getLogger("wharfline.ops")

RUNS = ("retry", "rollback", "deploy")  # actions that make a run
OURS = ("retry", "rollback")  # runs.origin of those that aren't an auto-deploy
RETRY_AFTER = {1: 60.0, 2: 300.0}
COOLDOWN = 600.0
HOUR, DAY = 3600.0, 86400.0
PER_HOUR = 5
TOO_LATE = HOUR  # a decision that couldn't be carried out in this time isn't any more
APPROVAL_TTL = HOUR
LOST = 120.0
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


@dataclass
class Checks:
    """What was looked at. ok: True | False (don't) | None (ask a person first)."""

    items: list[dict[str, Any]] = field(default_factory=list)

    def add(self, label: str, ok: bool | None, note: str = "") -> bool:
        self.items.append({"label": label, "ok": ok, **({"note": note} if note else {})})
        return ok is not False

    @property
    def no(self) -> str:
        """Why not: the first thing that said no."""
        return next((x.get("note") or x["label"] for x in self.items if x["ok"] is False), "")

    @property
    def ask(self) -> list[str]:
        return [x.get("note") or x["label"] for x in self.items if x["ok"] is None]


# ---------- plan ----------

def plan(db: Session, setup: rules.Setup, e: m.OpsEvent, now: float) -> None:
    """Does this rule have something to decide about this event? Whether to really do it is looked at right before."""
    if e.state != "open":
        return
    snap: dict[str, Any] = {"observe": setup.mode == "observe"}
    if setup.rule.key == "deploy_missed":
        actions.plan(db, setup, e, "deploy", e.dedup_key, now, snapshot=snap)
        return
    rec = db.get(m.Run, e.run_no) if e.run_no else None
    if rec is None or rec.status != "bad":
        return
    if setup.rule.key == "retry_before_change":
        if (rec.failure or {}).get("kind") != "before_change" or rec.origin == "rollback":
            return
        root, n = rec.no, 1
        if rec.origin == "retry":  # the next one of the same chain
            before = db.get(m.OpsAction, rec.ops_action_id) if rec.ops_action_id else None
            if before is None:
                return
            root, n = before.snapshot["root"], before.snapshot["try"] + 1
        if n > setup.params["tries"]:
            return
        actions.plan(db, setup, e, "retry", f"run:{root}:try:{n}", now, not_before=(rec.finished_at or now) + RETRY_AFTER.get(n, 300.0),
                     snapshot={**snap, "root": root, "try": n})
    elif setup.rule.key == "rollback_on_failure":
        job = db.get(m.Job, rec.job_id)
        if job and (job.image or any(x.get("var") for x in job.extra_images or [])):  # nothing to go back to otherwise
            actions.plan(db, setup, e, "rollback", f"run:{rec.no}", now, snapshot=snap)
    elif setup.rule.key == "pause_after_failures" and rec.origin not in OURS:
        job, n = db.get(m.Job, rec.job_id), setup.params["failures"]
        last = list(db.scalars(select(m.Run.status).where(m.Run.job_id == rec.job_id, m.Run.no <= rec.no, m.Run.status.in_(("ok", "bad")),
                                                          (m.Run.origin.is_(None)) | (m.Run.origin.not_in(OURS))).order_by(m.Run.no.desc()).limit(n)))
        if job and job.hook and not hold.paused(job) and last == ["bad"] * n:
            actions.plan(db, setup, e, "pause_hook", f"run:{rec.no}", now, snapshot={**snap, "failures": n})


# ---------- claim ----------

@dataclass
class Claimed:
    id: int
    digests: dict[str, str | None] = field(default_factory=dict)  # "<image>:<tag>" the job would go back to → what the registry has
    why: dict[str, str] = field(default_factory=dict)  # "<image>:<tag>" it would deploy → registryclient.look's why, "" when it is there


def claim(now: float) -> Claimed | None:
    """The next decision due. One run of ours at a time, none while most servers are out of reach."""
    with SessionLocal() as db:
        wait = detect.frozen(db) or bool(db.scalar(select(func.count()).select_from(m.OpsAction).where(m.OpsAction.action.in_(RUNS), m.OpsAction.state == "running")))
        q = select(m.OpsAction).where(m.OpsAction.action.in_((*RUNS, "pause_hook")), m.OpsAction.state == "planned",
                                      (m.OpsAction.not_before.is_(None)) | (m.OpsAction.not_before <= now))
        if wait:
            q = q.where((m.OpsAction.action == "pause_hook") | (m.OpsAction.snapshot["observe"].astext == "true") | (m.OpsAction.created_at < now - TOO_LATE))
        a = db.scalar(q.order_by(m.OpsAction.id).limit(1).with_for_update(skip_locked=True))
        if a is None:
            return None
        a.state, a.started_at, a.claimed_by = "running", now, actions.ME
        db.commit()
        got = Claimed(a.id)
        job = db.get(m.Job, a.job_id) if a.job_id else None
        e = db.get(m.OpsEvent, a.event_id)
        if a.action in RUNS and job and e and (a.action == "deploy" or db.get(m.Run, e.run_no)):
            _, tag, extra = would_run(db, a, e, job)
            ask = [(w.ref, w.tag) for w in preflight.versions(db, job.to_dict(), tag, extra)]
            if a.action == "rollback":
                ask += [(ref, to) for ref, to in goes_back_to(job).items() if valid(to)]
            for ref, tag in dict.fromkeys(ask):
                got.digests[f"{ref}:{tag}"], got.why[f"{ref}:{tag}"] = runner.ask_registry(db, ref, tag)
        return got


def would_run(db: Session, a: m.OpsAction, e: m.OpsEvent, job: m.Job) -> tuple[list[str], str, dict[str, str]]:
    """(server groups, main image tag, {VAR: tag}) of the run this decision would start."""
    if a.action == "deploy":
        main, extra = autodeploy.tags_for(job, e.detail["ref"], e.detail["tag"])
        return list(job.targets or []), main or (job.tag_now if valid(job.tag_now) else job.default_tag), extra
    rec = db.get(m.Run, e.run_no)
    groups = runner.run_groups(db, rec, job.to_dict())
    if a.action == "retry":
        return groups, rec.tag, dict(rec.extra_tags or {})
    return groups, job.tag_now if job.image else "-", {x["var"]: x.get("tagNow") or "" for x in job.extra_images or [] if x.get("var")}


def valid(tag: str | None) -> bool:
    return bool(tag) and tag not in ("-", "latest")


def goes_back_to(job: m.Job) -> dict[str, str]:
    """{image: the version that worked last}. tag_now only moves when a deploy succeeds, so right after a failure it is that."""
    out = {x["ref"]: x.get("tagNow") or "" for x in job.extra_images or [] if x.get("var")}
    return {**out, job.image: job.tag_now} if job.image else out


# ---------- start ----------

async def run_due(now: float | None = None) -> None:
    """Carry out what is due, one after another. On the event loop."""
    for _ in range(20):
        got = await asyncio.to_thread(claim, time.time() if now is None else now)
        if got is None:
            return
        start(got, time.time() if now is None else now)


def start(got: Claimed, now: float) -> None:
    """No await in here: nothing can change between the last look and the run's start."""
    with SessionLocal() as db:
        a = db.get(m.OpsAction, got.id)
        try:
            _start(db, a, got, now)
        except Exception as e:  # noqa: BLE001
            log.exception("ops action %s could not be carried out", got.id)
            db.rollback()
            a = db.get(m.OpsAction, got.id, populate_existing=True)
            if a.state == "running" and a.run_no is None:
                actions.finish(a, "failed", f"시작하지 못했어요: {type(e).__name__}", now)
                db.commit()


def _start(db: Session, a: m.OpsAction, got: Claimed, now: float) -> None:
    setup = rules.get(db, a.rule_key)
    job, e = db.get(m.Job, a.job_id) if a.job_id else None, db.get(m.OpsEvent, a.event_id)
    observe = bool((a.snapshot or {}).get("observe")) or setup.mode == "observe"
    c = Checks()
    todo: dict[str, Any] = {}
    if job is None or e is None:
        c.add("작업이 있어요", False, "작업이 지워졌어요")
    elif c.add("규칙이 켜져 있어요", setup.mode != "off", "" if setup.mode != "off" else "그 사이 규칙을 껐어요") and (
            c.add("너무 늦지 않았어요", now - a.created_at < TOO_LATE, "" if now - a.created_at < TOO_LATE else "한 시간 안에 할 수 없어서 하지 않았어요")):
        todo = {"retry": _retry, "rollback": _rollback, "deploy": _deploy, "pause_hook": _pause}[a.action](db, setup, a, e, job, got, c, now)
        if a.action in RUNS:
            _preflight(db, a, e, job, got, c)
    if not observe:
        stop = rules.pause_state(db)
        c.add("자동 대응이 멈춰 있지 않아요", not stop, "모두 멈추기가 켜져 있어요" if stop else "")
    a.snapshot = {**(a.snapshot or {}), "checks": c.items, **(todo.get("snapshot") or {})}
    if c.no:
        actions.finish(a, "skipped", c.no, now)
        db.commit()
        return
    if observe:
        actions.finish(a, "observed", f"켜져 있었다면 {todo['would_ask'] if c.ask else todo['would']}", now)
        db.commit()
        return
    if a.action == "pause_hook":
        hold.pause(job, todo["reason"], now)
        hook_paused(db, job, todo["reason"], now)
        s.log_act(db, "자동 배포 멈춤", f"{job.name} · {todo['reason']}", "warn")
        actions.finish(a, "ok", "자동 배포를 멈췄어요", now)
        db.commit()
        return
    if too_many(db, now):
        actions.finish(a, "skipped", f"한 시간에 {PER_HOUR}번 넘게 대응해서 모두 멈췄어요", now)
        db.commit()
        return
    hold.block(job, todo.get("block") or [])
    if a.action == "deploy":  # the same way a push goes; it makes the run (runner._auto_after)
        s.log_act(db, "놓친 이미지 배포", f"{job.name} · {todo['label']}", "warn")
        db.commit()
        runner.queue_auto(job.id, **todo["queue"], ops_action=a.id)
        return
    if c.ask:
        a.state, a.reason, a.expires_at = "waiting_approval", " · ".join(c.ask), now + APPROVAL_TTL
        runner.request_approval(db, **todo["run"], requested_by=None, ops_action=a.id)
    else:
        a.reason = todo["doing"]
        runner.start_run(db, **todo["run"], ops_action=a.id)


def newer_run(db: Session, rec: m.Run, ours: int | None = None) -> int | None:
    """A run of the job after this one, whatever became of it: someone or something is already on it."""
    return db.scalar(select(m.Run.no).where(m.Run.job_id == rec.job_id, m.Run.no > rec.no, (m.Run.ops_action_id.is_(None)) | (m.Run.ops_action_id != (ours or 0)))
                     .order_by(m.Run.no.desc()).limit(1))


def _quiet(db: Session, a: m.OpsAction, rec: m.Run | None, job: m.Job, c: Checks) -> None:
    n = newer_run(db, rec, a.id) if rec else runner.active_run(job.id)
    waits = job.id in runner.pending
    c.add("그 뒤로 새 배포가 없어요", not n and not waits, f"그 사이 #{n} 배포가 있었어요" if n else "새 버전이 배포를 기다리고 있어요" if waits else "")


def _cooldown(db: Session, a: m.OpsAction, job: m.Job, c: Checks, now: float) -> None:
    root = (a.snapshot or {}).get("root")
    last = [x for x in db.scalars(select(m.OpsAction).where(m.OpsAction.job_id == job.id, m.OpsAction.action.in_(RUNS), m.OpsAction.run_no.is_not(None),
                                                            m.OpsAction.id != a.id, m.OpsAction.finished_at > now - COOLDOWN))
            if root is None or (x.snapshot or {}).get("root") != root]
    c.add("최근 10분 동안 자동으로 한 일이 없어요", not last, "자동 대응을 한 지 10분이 안 됐어요" if last else "")


def _protected(job: m.Job, c: Checks) -> None:
    c.add("승인 없이 배포해도 되는 작업이에요", None if job.protected else True, "운영 보호 작업이라 승인을 받아요" if job.protected else "")


def _reachable(db: Session, job: m.Job, groups: list[str], c: Checks) -> None:
    """Every target server, not just one: going back on half of them leaves two versions running."""
    inv = db.scalar(select(m.Inventory).where(m.Inventory.name == job.inventory))
    hosts = [h for h in (inv.hosts if inv else []) if not groups or h.grp in groups]
    if executor.simulated():
        away = [h.name for h in hosts if s.host_skip(h.to_dict())]
    else:
        away = [h.name for h in hosts if executor.agent_skip(h, job.run_user or inv.ssh_user) or not HUB.online(h.id)]
    c.add("대상 서버가 모두 연결돼 있어요", bool(hosts) and not away, f"연결되지 않은 서버: {', '.join(away[:5])}" if away else "" if hosts else "대상 서버가 없어요")


def _preflight(db: Session, a: m.OpsAction, e: m.OpsEvent, job: m.Job, got: Claimed, c: Checks) -> None:
    """배포 전 확인, the same as for a deploy by hand: 막힘 stops it, 주의 is only written down. What a rule asks for beyond
    that (every server there, the old image still in the registry) stays its own."""
    groups, tag, extra = would_run(db, a, e, job)
    wanted = preflight.versions(db, job.to_dict(), tag, extra)
    for w in wanted:
        w.why = got.why.get(f"{w.ref}:{w.tag}", "unreachable")  # not asked: it changed since claim
    found = preflight.judge(db, job, groups, wanted)
    stop = preflight.stopped(found)
    c.add("배포 전 확인에서 막히지 않았어요", not stop, stop or " · ".join(x["reason"] for x in found if x["state"] == "warn"))


def _again(db: Session, rec: m.Run, job: m.Job, tag: str, extra: dict[str, str], trigger: str, origin: str) -> dict[str, Any]:
    j = job.to_dict()
    return {"job": j, "groups": runner.run_groups(db, rec, j), "requested_tag": tag, "trigger": trigger, "extra_tags": extra, "origin": origin}


def _retry(db: Session, setup: rules.Setup, a: m.OpsAction, e: m.OpsEvent, job: m.Job, got: Claimed, c: Checks, now: float) -> dict[str, Any]:
    rec, n = db.get(m.Run, e.run_no), a.snapshot["try"]
    c.add("서버를 바꾸기 전에 실패했어요", (rec.failure or {}).get("kind") == "before_change", failure.text(rec.failure))
    _quiet(db, a, rec, job, c)
    _cooldown(db, a, job, c, now)
    _protected(job, c)
    builds = [{"build_id": b.build_id, "image": b.image, "replaced": b.replaced, "replaced_by": b.replaced_by}
              for b in db.scalars(select(m.RunBuild).where(m.RunBuild.run_no == rec.no))]
    label = version(rec)
    return {"would": f"{label}{josa(label)} 다시 배포했을 거예요", "would_ask": f"{label}{josa(label)} 다시 배포할지 승인을 요청했을 거예요",
            "doing": f"{n}번째 다시 시도",
            "run": {**_again(db, rec, job, rec.tag, dict(rec.extra_tags or {}), f"자동 재시도 {n}번째 · #{rec.no} 실패", "retry"), "build_id": rec.build_id, "builds": builds}}


def _rollback(db: Session, setup: rules.Setup, a: m.OpsAction, e: m.OpsEvent, job: m.Job, got: Claimed, c: Checks, now: float) -> dict[str, Any]:
    rec = db.get(m.Run, e.run_no)
    kind = (rec.failure or {}).get("kind")
    # 1 it failed while changing the servers, and wasn't ours
    c.add("배포 단계에서 실패했어요", kind == "change", "" if kind == "change" else failure.LABELS.get(kind or "", "왜 실패했는지 알 수 없어요"))
    c.add("자동으로 만든 배포가 아니에요", rec.origin not in OURS, "" if rec.origin not in OURS else "자동 재시도나 되돌리기가 실패한 거라 더 하지 않아요")
    # 2 the job wants it
    c.add("작업의 “실패 시 되돌리기”가 켜져 있어요", bool(job.rollback), "" if job.rollback else "작업에서 “실패 시 되돌리기”를 껐어요")
    # 3 there is a version to go back to
    to = goes_back_to(job)
    ran = {**{x["ref"]: (rec.extra_tags or {}).get(x["var"], "") for x in job.extra_images or [] if x.get("var")}, **({job.image: rec.tag} if job.image else {})}
    changed = {ref: tag for ref, tag in to.items() if ran.get(ref) != tag}
    unknown = [ref for ref, tag in to.items() if not valid(tag)]
    label = ", ".join(tag if ref == job.image else f"{ref.rsplit('/', 1)[-1]} {tag}" for ref, tag in (changed or to).items())
    c.add("돌아갈 버전이 있어요", bool(changed) and not unknown,
          "마지막으로 성공한 버전을 알 수 없어요" if unknown else "" if changed else "실패한 버전이 지금 버전과 같아요")
    if changed and not unknown:
        gone = [k for k in (f"{r}:{t}" for r, t in to.items()) if not got.digests.get(k)]
        c.add("돌아갈 버전이 레지스트리에 있어요", not gone, f"레지스트리에서 찾지 못했어요: {', '.join(g.rsplit('/', 1)[-1] for g in gone)}" if gone else label)
        moved = [f"{r.rsplit('/', 1)[-1]}:{t}" for r, t in to.items()
                 if DIGEST.match(old := stored_digest(db, r, t)) and got.digests.get(f"{r}:{t}") not in (None, old)]
        if moved:
            c.add("같은 태그가 그때 그 이미지예요", None, f"태그가 다시 푸시됐어요: {', '.join(moved)}")
    # 4 everything else is as it was then
    last = db.scalar(select(m.Run).where(m.Run.job_id == job.id, m.Run.status == "ok").order_by(m.Run.no.desc()).limit(1))
    diff = jobconfig.differences(last.config if last else None, jobconfig.of(db, job))
    c.add("마지막 성공 뒤로 파일과 설정이 그대로예요", None if diff else True, " · ".join(diff))
    # 5 the servers are there and nothing newer is on its way
    _reachable(db, job, runner.run_groups(db, rec, job.to_dict()), c)
    _quiet(db, a, rec, job, c)
    # 6 운영 보호 always asks
    _protected(job, c)
    # limits
    done = list(db.scalars(select(m.OpsAction).where(m.OpsAction.job_id == job.id, m.OpsAction.action == "rollback", m.OpsAction.run_no.is_not(None), m.OpsAction.id != a.id)))
    today = sum(1 for x in done if (x.started_at or 0) > now - DAY)
    c.add(f"하루 {setup.params['perDay']}번을 넘지 않았어요", today < setup.params["perDay"], "" if today < setup.params["perDay"] else f"오늘 이미 {today}번 되돌렸어요")
    bad = [f"{ref}:{ran[ref]}" for ref in changed if ran.get(ref)]
    again = any((x.snapshot or {}).get("failed") == bad for x in done)
    c.add("이 버전으로는 처음 되돌려요", not again, "이 버전은 이미 한 번 되돌렸어요" if again else "")
    _cooldown(db, a, job, c, now)
    extra = {x["var"]: x.get("tagNow") or "" for x in job.extra_images or [] if x.get("var")}
    return {"would": f"{label}{josa(label, '으로', '로')} 되돌렸을 거예요", "would_ask": f"{label}{josa(label, '으로', '로')} 되돌릴지 승인을 요청했을 거예요",
            "doing": f"{label}{josa(label, '으로', '로')} 되돌리기", "block": bad, "snapshot": {"to": to, "failed": bad, "label": label},
            "run": _again(db, rec, job, job.tag_now if job.image else "-", extra, f"자동 되돌리기 · #{rec.no} 실패", "rollback")}


def _deploy(db: Session, setup: rules.Setup, a: m.OpsAction, e: m.OpsEvent, job: m.Job, got: Claimed, c: Checks, now: float) -> dict[str, Any]:
    ref, tag = e.detail["ref"], e.detail["tag"]
    due, built = autodeploy.expected(db, job, ref, tag)
    out = detect.went_out(db, job, ref, tag, e.detail["pushedAt"])
    c.add("지금도 자동 배포할 버전이에요", due, "" if due else hold.reason(job, [(ref, tag)]) or "자동 배포 설정이 바뀌었어요")
    c.add("아직 배포되지 않았어요", not out and e.state == "open", "그 사이 배포됐어요" if out or e.state != "open" else "")
    _quiet(db, a, None, job, c)
    _cooldown(db, a, job, c, now)
    _protected(job, c)
    main, extra = autodeploy.tags_for(job, ref, tag)
    label = f"{ref.rsplit('/', 1)[-1]}:{tag}"
    return {"would": f"{label}{josa(tag)} 배포했을 거예요", "would_ask": f"{label}{josa(tag)} 배포할지 승인을 요청했을 거예요", "label": label,
            "queue": {"main_tag": main, "extra_tags": extra, "build_id": built.id if built else None, "targets": buildrepos.image_targets(ref, job.image, job.extra_images)}}


def _pause(db: Session, setup: rules.Setup, a: m.OpsAction, e: m.OpsEvent, job: m.Job, got: Claimed, c: Checks, now: float) -> dict[str, Any]:
    n = a.snapshot["failures"]
    c.add(f"{n}번 연속 실패했어요", True)
    c.add("자동 배포가 켜져 있어요", job.hook and not hold.paused(job), "" if job.hook and not hold.paused(job) else "자동 배포가 이미 꺼져 있어요")
    ok = db.scalar(select(m.Run.no).where(m.Run.job_id == job.id, m.Run.no > (e.run_no or 0), m.Run.status == "ok").limit(1))
    c.add("그 뒤로 성공한 배포가 없어요", not ok, f"#{ok} 배포가 성공했어요" if ok else "")
    return {"reason": f"{n}번 연속 실패", "would": "이 작업의 자동 배포를 멈췄을 거예요"}


def stored_digest(db: Session, ref: str, tag: str) -> str:
    """The digest the tag had when it was first deployed; "" when it wasn't kept."""
    return db.scalar(select(m.ImageTag.digest).where(m.ImageTag.image_ref == ref, m.ImageTag.name == tag).order_by(m.ImageTag.pushed_at.desc()).limit(1)) or ""


def version(rec: m.Run) -> str:
    tags = [rec.tag] if rec.tag and rec.tag != "-" else []
    return ", ".join(tags + [f"{k} {v}" for k, v in (rec.extra_tags or {}).items()]) or rec.job


def josa(word: str, with_end: str = "을", without: str = "를") -> str:
    """을/를, 으로/로 after a version like v1.8.2, read out in Korean."""
    last = word[-1:]
    if "가" <= last <= "힣":
        end = (ord(last) - 0xAC00) % 28
        return with_end if end and not (end == 8 and with_end == "으로") else without
    ends = {"0": 21, "1": 8, "3": 16, "6": 1, "7": 8, "8": 8, "l": 8, "m": 16, "n": 4, "r": 8}.get(last.lower(), 0)
    return with_end if ends and not (ends == 8 and with_end == "으로") else without


def too_many(db: Session, now: float) -> bool:
    """More than a handful in an hour: something bigger is wrong. Everything stops until a person looks."""
    n = db.scalar(select(func.count()).select_from(m.OpsAction).where(m.OpsAction.action.in_(RUNS), m.OpsAction.run_no.is_not(None), m.OpsAction.started_at > now - HOUR))
    if n < PER_HOUR:
        return False
    rules.pause(db, "자동 대응", f"한 시간에 {PER_HOUR}번 넘게 대응했어요", now)
    events.report(db, Found("ops.paused", "all", "자동 대응을 모두 멈췄어요", f"한 시간에 {PER_HOUR}번 넘게 대응했어요. 원인을 확인한 뒤 다시 켜 주세요.", "bad"), now)
    s.log_act(db, "자동 대응 모두 멈춤", f"한 시간에 {PER_HOUR}번 초과", "bad")
    return True


def hook_paused(db: Session, job: m.Job, why: str, now: float) -> None:
    events.report(db, Found("hook.paused", f"job:{job.id}", f"{job.name} 자동 배포를 멈췄어요", f"{why} · 새 이미지가 와도 배포하지 않아요", "warn", job_id=job.id), now)


# ---------- settle ----------

def settle(db: Session, now: float) -> None:
    """Follow what was started to its end. Commits."""
    for a in db.scalars(select(m.OpsAction).where(m.OpsAction.action.in_(RUNS), m.OpsAction.state.in_(("running", "waiting_approval")))
                        .order_by(m.OpsAction.id).with_for_update(skip_locked=True)).all():
        rec = db.scalar(select(m.Run).where(m.Run.ops_action_id == a.id).with_for_update(of=m.Run))
        if rec is None:
            waits = a.action == "deploy" and a.job_id in runner.pending
            if a.state == "running" and not waits and (a.started_at or 0) < now - LOST:  # Wharfline stopped in the middle: never again by itself
                actions.finish(a, "unknown", "시작하는 도중에 Wharfline이 멈췄어요", now)
                events.report(db, Found("ops.unknown", f"action:{a.id}", "자동 대응이 끝났는지 알 수 없어요", "시작하는 도중에 Wharfline이 멈췄어요. 작업의 마지막 배포를 확인해 주세요.",
                                        "warn", job_id=a.job_id), now)
            continue
        a.run_no = rec.no
        if rec.status == "approval":
            if a.state == "running":  # a missed image of a 운영 보호 job: runner._auto_after asked
                a.state, a.expires_at = "waiting_approval", now + APPROVAL_TTL
            why = outdated(db, a, rec, now)
            if why:
                rec.status, rec.time, rec.decided_at = "rejected", "방금", datetime.now(timezone.utc)
                last = db.scalar(select(m.Run).where(m.Run.job_id == rec.job_id, m.Run.no != rec.no).order_by(m.Run.no.desc()).limit(1))
                if last:
                    runner.mark_job(db, rec.job_id, last.status)
                s.log_act(db, "배포 승인 만료", f"{rec.job} #{rec.no} · {why}", "warn")
                actions.finish(a, "skipped", why, now)
        elif rec.status == "ok":
            actions.finish(a, "ok", a.reason, rec.finished_at or now)
        elif rec.status == "bad":
            actions.finish(a, "failed", failure.text(rec.failure) or "배포에 실패했어요", rec.finished_at or now)
        elif rec.status in ("cancel", "rejected"):
            actions.finish(a, "skipped", "승인하지 않았어요" if rec.status == "rejected" else "배포를 취소했어요", now)
        else:
            a.state = "running"
    db.commit()


def outdated(db: Session, a: m.OpsAction, rec: m.Run, now: float) -> str:
    """Why an approval we asked for must not start any more; "" while it may. Looked at again when someone approves."""
    if a.expires_at and now > a.expires_at:
        return "한 시간 안에 승인하지 않아서 만료됐어요"
    n = newer_run(db, rec, a.id)
    if n:
        return f"그 사이 #{n} 배포가 있었어요"
    job = db.get(m.Job, rec.job_id)
    if a.action == "rollback" and job and (a.snapshot or {}).get("to") not in (None, goes_back_to(job)):
        return "그 사이 배포된 버전이 바뀌었어요"
    return ""


def approval_problem(db: Session, rec: m.Run) -> str:
    """For the approve button: "" when it may start (or isn't ours)."""
    a = db.get(m.OpsAction, rec.ops_action_id) if rec.ops_action_id else None
    return outdated(db, a, rec, time.time()) if a else ""


def dropped(db: Session, action_id: int | None, why: str) -> None:
    """The auto-deploy a missed image was handed to ended without a run (runner._auto_after). The caller commits."""
    a = db.get(m.OpsAction, action_id) if action_id else None
    if a and a.state == "running" and a.run_no is None:
        actions.finish(a, "failed", why)
