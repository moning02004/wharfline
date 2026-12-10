"""Jobs choose how long an auto-deploy waits after a push or a finished build (빌드 완료 대기 시간)

jobs.auto_delay: seconds, NULL for the server's default (WHARFLINE_AUTO_DELAY).

Revision ID: d9b4f2a6c1e8
Revises: c7a2e5f8d913
Create Date: 2026-12-10 10:00:00.000000

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'd9b4f2a6c1e8'
down_revision: str | None = 'c7a2e5f8d913'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('auto_delay', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('jobs', 'auto_delay')
