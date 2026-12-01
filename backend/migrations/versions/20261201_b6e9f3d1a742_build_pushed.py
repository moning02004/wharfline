"""Builds remember the images they pushed, so a deploy can wait until the build succeeds

builds.pushed: [{image, tag, held}]. held: not deployed yet, the build's success deploys it.

Revision ID: b6e9f3d1a742
Revises: a4d7e2c9f618
Create Date: 2026-12-01 23:55:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = 'b6e9f3d1a742'
down_revision: str | None = 'a4d7e2c9f618'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('builds', sa.Column('pushed', postgresql.JSONB(astext_type=sa.Text()),
                                      server_default=sa.text("'[]'::jsonb"), nullable=False))


def downgrade() -> None:
    op.drop_column('builds', 'pushed')
