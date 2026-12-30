"""A build remembers which attempt of its CI run it is (GitHub's run_attempt), so an event that arrives late
(a job "in progress" after the run was cancelled) no longer turns a finished build back into 빌드 중.

Revision ID: a8e4c2f7d915
Revises: c6a2e9f4b713
"""

import sqlalchemy as sa
from alembic import op

revision = "a8e4c2f7d915"
down_revision = "c6a2e9f4b713"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("builds", sa.Column("attempt", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("builds", "attempt")
