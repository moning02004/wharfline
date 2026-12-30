"""이미지마다 버전: when one tag variable is read by different images, each image gets its own version.

Jobs made before keep one version per variable (false), so nothing they deploy changes; new jobs start with it on.

Revision ID: c9f2a6d4e817
Revises: b5d1f9e3a742
"""

import sqlalchemy as sa
from alembic import op

revision = "c9f2a6d4e817"
down_revision = "b5d1f9e3a742"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("jobs", sa.Column("tag_per_image", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("jobs", "tag_per_image")
