"""Jobs may check that the service answers after a deploy (배포 후 확인)

jobs.verify: {kind: http, url, status, timeout} or {kind: health, timeout}; NULL is off, as before.

Revision ID: c6e1a4d8f702
Revises: a7d3e9b1c604
Create Date: 2026-12-27 11:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'c6e1a4d8f702'
down_revision: str | None = 'a7d3e9b1c604'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column('jobs', sa.Column('verify', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column('jobs', 'verify')
