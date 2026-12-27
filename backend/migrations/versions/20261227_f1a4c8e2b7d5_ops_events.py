"""자동 대응 1: ops_events, ops_rules, ops_actions; why a run failed, what started it, when it ended.

New tables, and columns without a default or NOT NULL, so nothing is rewritten and each lock lasts an instant.
Older rows keep NULL: "not kept back then".

Revision ID: f1a4c8e2b7d5
Revises: e3c7a9d2f418
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "f1a4c8e2b7d5"
down_revision = "e3c7a9d2f418"
branch_labels = None
depends_on = None

EMPTY = sa.text("'{}'::jsonb")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")  # give up rather than hold everyone up behind a long query
    op.create_table(
        "ops_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("severity", sa.String(8), nullable=False),
        sa.Column("dedup_key", sa.String(255), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("job_id", sa.String(32), nullable=True),
        sa.Column("host_id", sa.Integer(), nullable=True),
        sa.Column("run_no", sa.Integer(), nullable=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("detail", postgresql.JSONB(), server_default=EMPTY, nullable=False),
        sa.Column("count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("needs_eval", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("first_at", sa.Float(), nullable=False),
        sa.Column("last_at", sa.Float(), nullable=False),
        sa.Column("opened_at", sa.Float(), nullable=True),
        sa.Column("resolved_at", sa.Float(), nullable=True),
        sa.Column("muted_until", sa.Float(), nullable=True),
        sa.Column("muted_by", sa.String(255), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_events")),
    )
    op.create_index("uq_ops_events_active", "ops_events", ["dedup_key"], unique=True, postgresql_where=sa.text("state <> 'resolved'"))
    for col in ("kind", "dedup_key", "job_id"):
        op.create_index(op.f(f"ix_ops_events_{col}"), "ops_events", [col])
    op.create_table(
        "ops_rules",
        sa.Column("key", sa.String(48), nullable=False),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("params", postgresql.JSONB(), server_default=EMPTY, nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by", sa.String(255), nullable=True),
        sa.Column("updated_at", sa.Float(), nullable=True),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_ops_rules")),
    )
    op.create_table(
        "ops_actions",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=True),
        sa.Column("rule_key", sa.String(48), nullable=False),
        sa.Column("rule_version", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("trigger_key", sa.String(255), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("reason", sa.Text(), server_default="", nullable=False),
        sa.Column("snapshot", postgresql.JSONB(), server_default=EMPTY, nullable=False),
        sa.Column("job_id", sa.String(32), nullable=True),
        sa.Column("run_no", sa.Integer(), nullable=True),
        sa.Column("not_before", sa.Float(), nullable=True),
        sa.Column("expires_at", sa.Float(), nullable=True),
        sa.Column("claimed_by", sa.String(64), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("started_at", sa.Float(), nullable=True),
        sa.Column("finished_at", sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(["event_id"], ["ops_events.id"], name=op.f("fk_ops_actions_event_id_ops_events"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_actions")),
        sa.UniqueConstraint("rule_key", "action", "trigger_key", name=op.f("uq_ops_actions_rule_key")),
    )
    for col in ("event_id", "state", "job_id"):
        op.create_index(op.f(f"ix_ops_actions_{col}"), "ops_actions", [col])
    op.add_column("runs", sa.Column("finished_at", sa.Float(), nullable=True))
    op.add_column("runs", sa.Column("origin", sa.String(16), nullable=True))
    op.add_column("runs", sa.Column("failure", postgresql.JSONB(), nullable=True))
    op.add_column("runs", sa.Column("config", postgresql.JSONB(), nullable=True))
    op.add_column("jobs", sa.Column("hook_at", sa.Float(), nullable=True))


def downgrade() -> None:
    """What the loop noticed and did is lost; runs and jobs keep everything they had before."""
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("jobs", "hook_at")
    for col in ("config", "failure", "origin", "finished_at"):
        op.drop_column("runs", col)
    op.drop_table("ops_actions")
    op.drop_table("ops_rules")
    op.drop_table("ops_events")
