"""A build ended by hand (리소스 → 웹훅 › 상태 바꾸기) says so, so what its Git host reports next still counts:
"running" brings back 빌드 중, and its real end deploys as any end does.

Revision ID: b5d1f9e3a742
Revises: a8e4c2f7d915
"""

import sqlalchemy as sa
from alembic import op

revision = "b5d1f9e3a742"
down_revision = "a8e4c2f7d915"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("builds", sa.Column("hand_ended", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("builds", "hand_ended")
