"""jobs.sites: domains the job routes through the server's nginx proxy (/srv/nginx) after each deploy.

Revision ID: e3c7a9d2f418
Revises: d9b4f2a6c1e8
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e3c7a9d2f418"
down_revision = "d9b4f2a6c1e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("sites", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "sites")
