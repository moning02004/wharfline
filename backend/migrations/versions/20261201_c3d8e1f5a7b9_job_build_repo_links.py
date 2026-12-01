"""Jobs follow a build repo and keep web links; runs remember the build that started them

jobs.build_repo / build_branch: the Git repo (owner/name) whose CI runs show on the job and, with auto-deploy
on, deploy it when they succeed (None branch: any).
jobs.links: web links of the deployed service [{name, url}].
runs.build_id: the build whose success queued this auto-deploy (for /api/hooks/status).

Revision ID: c3d8e1f5a7b9
Revises: a7f3c91e2b04
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = 'c3d8e1f5a7b9'
down_revision: str | None = 'a7f3c91e2b04'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('jobs', sa.Column('build_repo', sa.String(length=255), nullable=True))
    op.add_column('jobs', sa.Column('build_branch', sa.String(length=255), nullable=True))
    op.add_column('jobs', sa.Column('links', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.create_index(op.f('ix_jobs_build_repo'), 'jobs', ['build_repo'], unique=False)
    op.add_column('runs', sa.Column('build_id', sa.Integer(), nullable=True))
    op.create_index(op.f('ix_runs_build_id'), 'runs', ['build_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_runs_build_id'), table_name='runs')
    op.drop_column('runs', 'build_id')
    op.drop_index(op.f('ix_jobs_build_repo'), table_name='jobs')
    op.drop_column('jobs', 'links')
    op.drop_column('jobs', 'build_branch')
    op.drop_column('jobs', 'build_repo')
