"""Where a job deploys to. A job's 배포 방식 (Job.deploy_kind) picks one of these; everything else (runs, approvals,
자동 배포, 자동 대응, the pages) asks here and doesn't care which it is.

  compose      a group of servers with the Wharfline agent (compose files, scripts, playbooks): app/executor.py
  kubernetes   a workload in a cluster: app/k8s

Going back to an older version is not a separate thing: in both it is a deploy of that version (origin "rollback"), and
the version running now is Job.tag_now in both, which moves only when a deploy succeeds.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import executor
from . import models as m
from . import store as s
from .agenthub import HUB


class Reach(NamedTuple):
    """Can every target be deployed to now? For a rule that would act by itself."""

    label: str
    ok: bool
    note: str


class Deployer(Protocol):
    def place(self, db: Session, job: dict) -> str: ...
    # The inventory, or the cluster, by name.

    def label(self, db: Session, job: dict, groups: list[str]) -> str: ...
    # Which part of it: kept on the run (Run.target).

    def view(self, db: Session, job: dict) -> dict[str, Any]: ...
    # Targets and their state in the shape the job pages use: {inventory, inventoryHostCount, targetLabel, targetHosts, groups}.

    def blocked(self, db: Session, job: dict, groups: list[str]) -> str: ...
    # Why a deploy can't start at all; "" when it may.

    def reach(self, db: Session, job: m.Job, groups: list[str]) -> Reach: ...

    def simulated(self) -> bool: ...

    def steps(self, db: Session, job: dict) -> list[str]: ...

    def plan(self, db: Session, job: dict, groups: list[str], no: int, tag: str, head: list[executor.Line]) -> executor.Plan: ...
    # What executor.execute carries out: the deploy, watching how it goes, and why it failed (plan.track).

    def describe(self, db: Session, job: dict, groups: list[str]) -> str: ...
    # The targets on one line, for the run's log.


NO_SERVER = "배포할 수 있는 서버가 없어요"


class Servers:
    def place(self, db: Session, job: dict) -> str:
        return job["inventory"]

    def label(self, db: Session, job: dict, groups: list[str]) -> str:
        return s.target_label(groups, s.inv_of(db, job))

    def view(self, db: Session, job: dict) -> dict[str, Any]:
        return self.view_of(s.inv_of(db, job), job)

    @staticmethod
    def view_of(inv: dict | None, job: dict) -> dict[str, Any]:
        with_skip = lambda hs: [{**h, "skip": s.host_skip(h)} for h in hs]  # noqa: E731
        return {"inventoryHostCount": len(inv["hosts"]) if inv else 0, "targetLabel": s.target_label(job["targets"], inv),
                "targetHosts": with_skip(s.target_hosts(inv, job["targets"])), "groups": {g: with_skip(hs) for g, hs in s.groups_of(inv).items()}}

    def blocked(self, db: Session, job: dict, groups: list[str]) -> str:
        return "" if any(not s.host_skip(h) for h in s.target_hosts(s.inv_of(db, job), groups)) else NO_SERVER

    def reach(self, db: Session, job: m.Job, groups: list[str]) -> Reach:
        """Every target server, not just one: going back on half of them leaves two versions running."""
        inv = db.scalar(select(m.Inventory).where(m.Inventory.name == job.inventory))
        hosts = [h for h in (inv.hosts if inv else []) if not groups or h.grp in groups]
        if executor.simulated():
            away = [h.name for h in hosts if s.host_skip(h.to_dict())]
        else:
            away = [h.name for h in hosts if executor.agent_skip(h, job.run_user or inv.ssh_user) or not HUB.online(h.id)]
        return Reach("대상 서버가 모두 연결돼 있어요", bool(hosts) and not away,
                     f"연결되지 않은 서버: {', '.join(away[:5])}" if away else "" if hosts else "대상 서버가 없어요")

    def simulated(self) -> bool:
        return executor.simulated()

    def steps(self, db: Session, job: dict) -> list[str]:
        return executor.step_names(db, job)

    def plan(self, db: Session, job: dict, groups: list[str], no: int, tag: str, head: list[executor.Line]) -> executor.Plan:
        return executor.build_plan(db, job, groups, no, tag, head)

    def describe(self, db: Session, job: dict, groups: list[str]) -> str:
        inv = s.inv_of(db, job)
        return f"{job['inventory']} / {s.target_label(groups, inv)} → {', '.join(h['ip'] for h in s.target_hosts(inv, groups))}"


SERVERS = Servers()


def of(job: dict | m.Job) -> Deployer:
    kind = job["deployKind"] if isinstance(job, dict) else job.deploy_kind
    if kind == "kubernetes":
        from .k8s.deployer import CLUSTERS

        return CLUSTERS
    return SERVERS
