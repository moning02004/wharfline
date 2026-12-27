"""배포 전 확인 for a job that deploys to a cluster: is it there, does the login work, and would the workload take a new
image? The cluster itself is asked (`ask`, over the network, without the database); app/preflight.py puts it in words."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from .. import crypto
from .. import models as m
from . import rollout, state
from .check import TIMEOUT
from .client import Kube, KubeError
from .deployer import CLUSTERS


@dataclass
class Seen:
    away: str = ""  # why the cluster can't be used; "" when it answered
    unsure: str = ""  # it answered something that says neither yes nor no
    refused: str = ""  # why this workload can't be deployed to
    new: str = ""  # the workload isn't there yet and the deploy makes it (a job that applies manifests)
    ready: int | None = None
    want: int | None = None


def conn_of(db: Session, job: m.Job) -> dict[str, Any] | Seen:
    """The login to ask with, or what is already known to be wrong."""
    c = CLUSTERS.cluster(db, job.kube)
    if c is None:
        return Seen(away="이 작업의 클러스터가 지워졌어요")
    try:
        return c.connection()
    except crypto.CryptoError:
        return Seen(away="저장된 접속 정보를 풀 수 없어요")


def ask(conn: dict[str, Any] | Seen, t: dict[str, Any]) -> Seen:
    if isinstance(conn, Seen):
        return conn
    try:
        w = Kube(conn, TIMEOUT).workload(t)
    except KubeError as e:
        if e.kind in ("connect", "lost", "auth"):
            return Seen(away=str(e))
        if e.kind == "missing" and t.get("mode") == "manifest":
            return Seen(new=f"{t['kind']} {t['name']}")
        if e.kind == "missing":
            return Seen(refused=f"{t['namespace']} 네임스페이스에 {t['kind']} {t['name']}이(가) 없어요")
        return Seen(refused=str(e)) if e.kind == "forbidden" else Seen(unsure=str(e))
    # What applying the yaml would change is asked by a dry run in the deploy itself (apply.py), before anything is touched.
    if t.get("mode") != "manifest" and (why := rollout.cannot(w, t, state.container_image(w, t["container"]))):
        return Seen(refused=why)
    now = state.summary(w, t["container"])
    return Seen(ready=now["ready"], want=now["want"])


def last(db: Session, job: m.Job) -> Seen:
    """What the regular check saw, for when nobody asked just now."""
    c = CLUSTERS.cluster(db, job.kube)
    if why := CLUSTERS.trouble(c):
        return Seen(away=why)
    now = ((c.info or {}).get("workloads") or {}).get(state.key_of(job.kube))
    if not now and job.kube.get("mode") == "manifest":
        return Seen(new=f"{job.kube['kind']} {job.kube['name']}")
    return Seen(ready=now["ready"], want=now["want"]) if now else Seen(unsure="아직 클러스터에서 확인하지 못했어요")
