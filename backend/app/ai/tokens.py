"""API tokens: an outside agent signs in as one member, with that member's role and never more.

  read  looks only
  run   may also ask for deploys, as far as the member's role goes; a 운영 보호 job always becomes an approval request

The token is shown once. What is kept is its SHA-256: it is long and random, so nothing slower is needed.
"""

from __future__ import annotations

import secrets
import time

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import authn
from .. import models as m
from .. import store as s

PREFIX = "wfl_"
SCOPES = ("read", "run")
DAYS = (30, 90, 365)
MAX_EACH = 20
TOUCH = 60.0


def create(db: Session, who: m.Member, name: str, scope: str, days: int) -> tuple[m.ApiToken, str]:
    text, now = PREFIX + secrets.token_urlsafe(32), time.time()
    row = m.ApiToken(name=name, member_email=who.email, member=who, token_hash=authn.token_hash(text), hint=text[-4:], scope=scope, created_at=now, expires_at=now + days * 86400)
    db.add(row)
    db.flush()
    return row, text


def live(db: Session, email: str) -> int:
    return len(db.scalars(select(m.ApiToken.id).where(m.ApiToken.member_email == email, m.ApiToken.revoked_at.is_(None), m.ApiToken.expires_at > time.time())).all())


def revoke_all(db: Session, who: m.Member, why: str) -> int:
    """Every token of this member stops working, and the activity log says so. The caller commits."""
    n = db.execute(update(m.ApiToken).where(m.ApiToken.member_email == who.email, m.ApiToken.revoked_at.is_(None), m.ApiToken.expires_at > time.time())
                   .values(revoked_at=time.time())).rowcount
    if n:
        s.log_act(db, "API 토큰 폐기", f"{who.name} · {n}개 · {why}", "warn")
    return n


def find(db: Session, text: str) -> m.ApiToken | None:
    """The live token, or None: unknown, expired and revoked all look the same."""
    if not text.startswith(PREFIX):
        return None
    row = db.scalar(select(m.ApiToken).where(m.ApiToken.token_hash == authn.token_hash(text)))
    now = time.time()
    if row is None or row.revoked_at or row.expires_at <= now:
        return None
    if now - (row.last_used_at or 0) > TOUCH:
        db.execute(update(m.ApiToken).where(m.ApiToken.id == row.id).values(last_used_at=now))
        db.commit()
    return row
