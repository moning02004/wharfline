"""How much the AI was used, by day, feature and model (관리 › AI › 사용량). Numbers only: nothing that was asked or said.

Only what Wharfline itself asks with its own key; an outside agent over /api/mcp pays for its own.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .. import models as m
from ..db import SessionLocal

log = logging.getLogger("wharfline.ai")

FEATURES = {"explain": "실패 이유 설명", "advice": "문제 먼저 살펴보기", "chat": "도우미", "test": "연결 테스트"}


def record(feature: str, model: str, sent: int = 0, got: int = 0, failed: bool = False, demo: bool = False) -> None:
    """One request. In a session of its own, and a problem here never gets in the way of an answer."""
    try:
        t = m.AiUsage
        q = insert(t).values(day=date.today(), feature=feature, model=model[:64], demo=demo, calls=1, failed=int(failed), sent=sent, got=got)
        q = q.on_conflict_do_update(index_elements=["day", "feature", "model"], set_={
            "calls": t.calls + 1, "failed": t.failed + q.excluded.failed, "sent": t.sent + q.excluded.sent, "got": t.got + q.excluded.got})
        with SessionLocal() as db:
            db.execute(q)
            db.commit()
    except Exception:  # noqa: BLE001
        log.exception("could not record AI usage")


def tokens(usage: Any) -> tuple[int, int]:
    """(read, written) of a response. What came from or went to the cache was read too."""
    n = lambda k: int(getattr(usage, k, None) or 0)  # noqa: E731
    return n("input_tokens") + n("cache_creation_input_tokens") + n("cache_read_input_tokens"), n("output_tokens")


def view(db: Session, days: int, demo: bool) -> dict[str, Any]:
    """The last `days` days, today included. `demo`: made-up answers instead of real ones; the two are never added up."""
    t = m.AiUsage
    rows = {f: r for f, *r in db.execute(select(t.feature, func.sum(t.calls), func.sum(t.failed), func.sum(t.sent), func.sum(t.got))
                                         .where(t.day > date.today() - timedelta(days=days), t.demo.is_(demo)).group_by(t.feature))}
    names = ("calls", "failed", "sent", "got")
    features = [{"key": k, "label": label, **dict(zip(names, map(int, rows.get(k, (0, 0, 0, 0)))))} for k, label in FEATURES.items()]
    return {"days": days, "demo": demo, "features": features, "total": {k: sum(f[k] for f in features) for k in names}}
