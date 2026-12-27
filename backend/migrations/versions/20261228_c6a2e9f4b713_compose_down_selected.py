"""고른 서비스만 내렸다가 올리기: which services a compose job, or one run of it, takes down first.

Revision ID: c6a2e9f4b713
Revises: b3f7d1e8a925
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c6a2e9f4b713"
down_revision = "b3f7d1e8a925"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")  # give up rather than hold everyone up behind a long query
    op.add_column("jobs", sa.Column("down_services", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("runs", sa.Column("down_services", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("UPDATE jobs SET up_mode = NULL WHERE up_mode = 'some'")  # the version before doesn't know it
    op.execute("UPDATE runs SET up_mode = 'replace' WHERE up_mode = 'some'")
    op.drop_column("runs", "down_services")
    op.drop_column("jobs", "down_services")
