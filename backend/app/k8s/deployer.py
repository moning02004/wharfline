"""Deploying to a cluster, in the shape of app/deployers.py. Pages read what was last seen of a cluster (Cluster.info);
only a deploy, the job's page and the connection check ask the cluster itself."""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy.orm import Session

from .. import crypto, executor
from .. import models as m
from ..deployers import Reach
from . import check, rollout
from .state import key_of


def place_text(t: dict[str, Any]) -> str:
    return f"{t['namespace']} · {t['name']}"


class Clusters:
    @staticmethod
    def cluster(db: Session, t: dict[str, Any]) -> m.Cluster | None:
        return db.get(m.Cluster, t["cluster"])

    def place(self, db: Session, job: dict) -> str:
        c = self.cluster(db, job["kube"])
        return c.name if c else "지워진 클러스터"

    def label(self, db: Session, job: dict, groups: list[str]) -> str:
        return place_text(job["kube"])

    def view(self, db: Session, job: dict) -> dict[str, Any]:
        """The workload in the place of a server, so what shows and counts servers shows and counts it too."""
        t, c = job["kube"], self.cluster(db, job["kube"])
        seen = ((c.info or {}).get("workloads") or {}).get(key_of(t)) if c else None
        why = self.trouble(c)
        one = {"name": t["name"], "ip": t["kind"], "port": 22, "user": "", "group": t["namespace"], "hostKey": "ok", "status": "off" if why else "on",
               "mode": "cluster", "agent": None, "skip": why, "ready": seen["ready"] if seen else None, "want": seen["want"] if seen else None}
        return {"inventory": self.place(db, job), "inventoryHostCount": 1, "targetLabel": place_text(t), "targetHosts": [one], "groups": {t["namespace"]: [one]}}

    @staticmethod
    def trouble(c: m.Cluster | None) -> str:
        return "클러스터가 지워졌어요" if c is None else f"클러스터에 연결할 수 없어요: {c.error}" if c.error else ""

    def blocked(self, db: Session, job: dict, groups: list[str]) -> str:
        return self.trouble(self.cluster(db, job["kube"]))

    def reach(self, db: Session, job: m.Job, groups: list[str]) -> Reach:
        why = self.trouble(self.cluster(db, job.kube))
        return Reach("클러스터에 연결돼 있어요", not why, why)

    def simulated(self) -> bool:
        return False  # a cluster is only there when someone registered one

    def steps(self, db: Session, job: dict) -> list[str]:
        return list(rollout.STEPS)

    def plan(self, db: Session, job: dict, groups: list[str], no: int, tag: str, head: list[executor.Line]) -> executor.Plan:
        t = job["kube"]
        plan = rollout.KubePlan(no=no, kind="kubernetes", job_name=job["name"], steps=self.steps(db, job), head=head, job_id=job["id"],
                                target=t, place=place_text(t), timeout=float(t["timeout"]), done_label=f"{job['image'].split('/')[-1]}:{tag}")
        plan.extra_vars = {"image_ref": f"{job['image']}:{tag}"}
        plan.pins = [{"ref": job["image"], "tag": tag, "role": "main", "var": "", "tagVar": ""}]
        plan.track.cluster = True
        c = self.cluster(db, t)
        try:
            for r in executor._registry_rows(db, job):  # to ask the registry which image the tag is; the cluster pulls with its own login
                plan.registries.append(executor.Registry(r.host, r.user, r.get_secret() or ""))
                plan.secrets.append(plan.registries[-1].password)
            if c is None:
                plan.error = "이 작업의 클러스터가 지워졌어요. 작업을 편집해서 다시 골라 주세요."
            else:
                plan.conn = c.connection()
                plan.secrets += [x for x in (plan.conn.get("token"), plan.conn.get("key")) if x]
        except crypto.CryptoError as e:
            plan.error = f"암호화된 접속 정보를 풀지 못했어요: {e}"
        plan.deploy = deploy
        return plan

    def describe(self, db: Session, job: dict, groups: list[str]) -> str:
        t = job["kube"]
        return f"{self.place(db, job)} / {t['namespace']} → {t['kind']} {t['name']} (컨테이너 {t['container']})"


async def deploy(plan: executor.Plan, out: executor.Out) -> bool:
    try:
        return await rollout.run(plan, out)
    finally:  # the lists show the new state right away, not at the next check
        asyncio.get_running_loop().run_in_executor(None, check.one, plan.target["cluster"])


CLUSTERS = Clusters()
