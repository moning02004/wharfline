"""runs.manifests: the yaml a run applied to a cluster, so going back applies the same again.

Revision ID: d9b2e7c5a1f4
Revises: c4d8f0a6e3b2
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "d9b2e7c5a1f4"
down_revision = "c4d8f0a6e3b2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")  # give up rather than hold everyone up behind a long query
    op.add_column("runs", sa.Column("manifests", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("runs", "manifests")
