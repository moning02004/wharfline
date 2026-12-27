"""AI: kept answers about failed runs (ai_answers) and API tokens for outside agents (api_tokens). Two new tables, nothing else changes.

Revision ID: c4e9a1f7d263
Revises: c4d8f0a6e3b2
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4e9a1f7d263"
down_revision = "c4d8f0a6e3b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "ai_answers",
        sa.Column("run_no", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("answer", postgresql.JSONB(), nullable=False),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("demo", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.ForeignKeyConstraint(["run_no"], ["runs.no"], name=op.f("fk_ai_answers_run_no_runs"), ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_no", name=op.f("pk_ai_answers")),
    )
    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("name", sa.String(40), nullable=False),
        sa.Column("member_email", sa.String(255), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("hint", sa.String(8), nullable=False),
        sa.Column("scope", sa.String(8), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("last_used_at", sa.Float(), nullable=True),
        sa.Column("revoked_at", sa.Float(), nullable=True),
        sa.ForeignKeyConstraint(["member_email"], ["members.email"], name=op.f("fk_api_tokens_member_email_members"), ondelete="CASCADE", onupdate="CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_tokens")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_api_tokens_token_hash")),
    )
    op.create_index(op.f("ix_api_tokens_member_email"), "api_tokens", ["member_email"])


def downgrade() -> None:
    op.drop_table("api_tokens")
    op.drop_table("ai_answers")
