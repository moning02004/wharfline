"""Jobs whose files come from a repo may ask before deploying files that changed there

jobs.detect_changes: a deploy whose repo files differ from the job's saved ones waits for someone to look at them
(the deploy dialog asks; an auto-deploy waits for approval). Off: the repo's files just go out.

Revision ID: c7a2e5f8d913
Revises: b6e9f3d1a742
Create Date: 2026-12-06 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = 'c7a2e5f8d913'
down_revision: str | None = 'b6e9f3d1a742'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('detect_changes', sa.Boolean(), server_default=sa.text('false'), nullable=False))


def downgrade() -> None:
    op.drop_column('jobs', 'detect_changes')
