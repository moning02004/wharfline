"""What an AI wrote on an event of 자동 대응 (ops_advice). One new table, nothing else changes.

Revision ID: e2b7c5d81f04
Revises: c4e9a1f7d263
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e2b7c5d81f04"
down_revision = "c4e9a1f7d263"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "ops_advice",
        sa.Column("event_id", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("state", sa.String(8), nullable=False),
        sa.Column("answer", postgresql.JSONB(), nullable=True),
        sa.Column("model", sa.String(64), server_default=sa.text("''"), nullable=False),
        sa.Column("demo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("job_ids", postgresql.JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("tell", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("asked_at", sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(["event_id"], ["ops_events.id"], name=op.f("fk_ops_advice_event_id_ops_events"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_ops_advice")),
    )
    op.create_index(op.f("ix_ops_advice_asked_at"), "ops_advice", ["asked_at"])


def downgrade() -> None:
    op.drop_table("ops_advice")
