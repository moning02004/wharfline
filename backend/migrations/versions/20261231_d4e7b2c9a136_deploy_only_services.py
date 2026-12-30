"""배포할 서비스: a run, or a job's auto deploys, can start only some of a compose file's services.

Revision ID: d4e7b2c9a136
Revises: c9f2a6d4e817
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d4e7b2c9a136"
down_revision = "c9f2a6d4e817"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("jobs", sa.Column("auto_services", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column("runs", sa.Column("only_services", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("runs", "only_services")
    op.drop_column("jobs", "auto_services")
