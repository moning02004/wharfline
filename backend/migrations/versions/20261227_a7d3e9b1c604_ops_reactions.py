"""자동 대응 2: which decision started a run (one each), and 자동 배포 held back by a rule.

Both columns are nullable without a default. runs is small (one row per deploy), so the unique index is built in an instant.

Revision ID: a7d3e9b1c604
Revises: f1a4c8e2b7d5
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "a7d3e9b1c604"
down_revision = "f1a4c8e2b7d5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("runs", sa.Column("ops_action_id", sa.Integer(), nullable=True))
    op.create_unique_constraint(op.f("uq_runs_ops_action_id"), "runs", ["ops_action_id"])
    op.add_column("jobs", sa.Column("hook_hold", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    """A job held back deploys by itself again: the older version doesn't know the hold."""
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("jobs", "hook_hold")
    op.drop_constraint(op.f("uq_runs_ops_action_id"), "runs", type_="unique")
    op.drop_column("runs", "ops_action_id")
