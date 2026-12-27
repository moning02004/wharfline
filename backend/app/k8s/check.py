"""Are the clusters there, and how are the workloads that jobs deploy to? Asked by the ops loop (once a minute, more often
while one is away), after a deploy, and by 연결 테스트. What was seen is kept on the cluster's row for the pages."""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import crypto
from .. import models as m
from ..db import SessionLocal
from . import state
from .client import Kube, KubeError, probe

log = logging.getLogger("wharfline.k8s")

EVERY = 55.0
TIMEOUT = 5.0


def targets(db: Session, cluster_id: str) -> list[dict[str, Any]]:
    return [j.kube for j in db.scalars(select(m.Job).where(m.Job.deploy_kind == "kubernetes")) if j.kube["cluster"] == cluster_id]


def ask(conn: dict[str, Any], ts: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
    """(what is wrong with the connection, {workload key: what lists show}). Over the network, without the database."""
    try:
        k = Kube(conn, TIMEOUT)
        k.may("list", "", "pods", conn["namespace"])  # answers only a working login
    except KubeError as e:
        return str(e), {}
    seen = {}
    for t in ts:
        try:
            seen[state.key_of(t)] = state.summary(k.workload(t), t["container"])
        except KubeError:
            continue  # deleted, or not allowed: the job's page says which
    return "", seen


def save(db: Session, cluster_id: str, error: str, seen: dict[str, Any], now: float, **info: Any) -> m.Cluster | None:
    c = db.get(m.Cluster, cluster_id, with_for_update=True, populate_existing=True)
    if c is None:
        return None
    c.checked_at, c.error = now, error[:300]
    if error:
        c.fails += 1
    else:
        c.seen_at, c.fails = now, 0
        c.info = {**(c.info or {}), **info, "workloads": seen}
    return c


def one(cluster_id: str) -> None:
    """Look at one cluster now. In a thread."""
    try:
        with SessionLocal() as db:
            c = db.get(m.Cluster, cluster_id)
            if c is None:
                return
            conn, ts = c.connection(), targets(db, cluster_id)
        error, seen = ask(conn, ts)
        with SessionLocal() as db:
            save(db, cluster_id, error, seen, time.time())
            db.commit()
    except Exception:  # noqa: BLE001 - the next round looks again
        log.exception("could not check cluster %s", cluster_id)


def due(db: Session, now: float) -> None:
    """Every cluster not looked at for a while, all at once; one that was away is asked each round. The caller commits."""
    todo = []
    for c in db.scalars(select(m.Cluster).order_by(m.Cluster.ord)):
        if not c.error and now - (c.checked_at or 0) < EVERY:
            continue
        try:
            todo.append((c.id, c.connection(), targets(db, c.id)))
        except crypto.CryptoError:
            save(db, c.id, "저장된 접속 정보를 풀 수 없어요", {}, now)
    db.commit()  # nothing is held while the clusters answer
    if todo:
        with ThreadPoolExecutor(8) as pool:
            for (cid, *_), (error, seen) in zip(todo, pool.map(lambda x: ask(x[1], x[2]), todo)):
                save(db, cid, error, seen, now)
        db.flush()


def test(db: Session, c: m.Cluster) -> m.Cluster:
    """연결 테스트: everything about the connection, kept. The caller commits; a failed one is kept too."""
    conn, ts, now = c.connection(), targets(db, c.id), time.time()
    try:
        found = probe(conn)
    except KubeError as e:
        return save(db, c.id, str(e), {}, now)
    return save(db, c.id, "", ask(conn, ts)[1], now, **found)
