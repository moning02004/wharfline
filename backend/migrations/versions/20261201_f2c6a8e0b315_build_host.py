"""Builds remember which Git host they ran on

The same owner/name on two hosts (GitHub and a Gitea, say) is two repos, and their run ids may be equal.
builds.host comes from the build's address ("" when it has none), and a build is now unique per host.

Revision ID: f2c6a8e0b315
Revises: e5b1d7a9c204
Create Date: 2026-12-01 23:10:00.000000
"""

from collections.abc import Sequence
from urllib.parse import urlsplit

import sqlalchemy as sa
from alembic import op


revision: str = 'f2c6a8e0b315'
down_revision: str | None = 'e5b1d7a9c204'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def host_of(url: str | None) -> str:
    """Same as app.buildrepos.host_of when this was written."""
    try:
        u = urlsplit(url or "")
        host, port = (u.hostname or "").lower(), u.port
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not host:
        return ""
    if host == "www.github.com":
        host = "github.com"
    return host if port in (None, {"http": 80, "https": 443}[u.scheme]) else f"{host}:{port}"


def upgrade() -> None:
    op.add_column('builds', sa.Column('host', sa.String(length=255), server_default='', nullable=False))
    db = op.get_bind()
    for b in db.execute(sa.text("SELECT id, url FROM builds WHERE url IS NOT NULL")).all():
        if host := host_of(b.url):
            db.execute(sa.text("UPDATE builds SET host = :host WHERE id = :id"), {"host": host[:255], "id": b.id})
    op.drop_constraint(op.f('uq_builds_repo'), 'builds', type_='unique')
    op.create_unique_constraint(op.f('uq_builds_host'), 'builds', ['host', 'repo', 'run_id'])


def downgrade() -> None:
    """Without hosts only one build per repo and run id can stay: the newest."""
    op.drop_constraint(op.f('uq_builds_host'), 'builds', type_='unique')
    op.execute("DELETE FROM builds a USING builds b WHERE a.repo = b.repo AND a.run_id = b.run_id AND a.id < b.id")
    op.create_unique_constraint(op.f('uq_builds_repo'), 'builds', ['repo', 'run_id'])
    op.drop_column('builds', 'host')
