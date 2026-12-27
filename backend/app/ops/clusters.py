"""Kubernetes clusters that can't be reached. Looking also refreshes what the pages show of them (app/k8s/check.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import models as m
from ..k8s import check
from . import events
from .events import Found

if TYPE_CHECKING:
    from .detect import Look

FAILS = 3  # checks in a row, about 45 seconds: one lost answer is nothing


def offline(db: Session, look: Look) -> None:
    check.due(db, look.now)
    found, keep = [], []
    for c in db.scalars(select(m.Cluster).where(m.Cluster.error != "")):
        if c.fails >= FAILS:
            found.append(Found("cluster.offline", f"cluster:{c.id}", f"{c.name} 클러스터 연결 끊김", f"{c.error} · 이 클러스터에 배포할 수 없어요", "bad",
                               detail={"over": f"{c.name} 클러스터에 다시 연결됐어요"}))
        else:
            keep.append(f"cluster:{c.id}")
    events.sync(db, "cluster.offline", found, keep, now=look.now)
