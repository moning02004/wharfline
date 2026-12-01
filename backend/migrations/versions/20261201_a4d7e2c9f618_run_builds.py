"""A run remembers every build that went into it, per image

Builds close together share one auto-deploy, but runs.build_id keeps only the last one. run_builds has a row
for each image a build brought to a run, and says when another build's version of it was deployed instead
(replaced; replaced_by is that build, NULL when it isn't known). Runs made before get one row for their build.

Revision ID: a4d7e2c9f618
Revises: f2c6a8e0b315
Create Date: 2026-12-01 23:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op


revision: str = 'a4d7e2c9f618'
down_revision: str | None = 'f2c6a8e0b315'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'run_builds',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('run_no', sa.Integer(), nullable=False),
        sa.Column('build_id', sa.Integer(), nullable=False),
        sa.Column('image', sa.String(length=512), server_default='', nullable=False),
        sa.Column('replaced', sa.Boolean(), server_default=sa.text('false'), nullable=False),
        sa.Column('replaced_by', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['run_no'], ['runs.no'], name=op.f('fk_run_builds_run_no_runs'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['build_id'], ['builds.id'], name=op.f('fk_run_builds_build_id_builds'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['replaced_by'], ['builds.id'], name=op.f('fk_run_builds_replaced_by_builds'), ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_run_builds')),
    )
    op.create_index(op.f('ix_run_builds_run_no'), 'run_builds', ['run_no'], unique=False)
    op.create_index(op.f('ix_run_builds_build_id'), 'run_builds', ['build_id'], unique=False)
    op.execute("INSERT INTO run_builds (run_no, build_id) SELECT r.no, r.build_id FROM runs r JOIN builds b ON b.id = r.build_id")


def downgrade() -> None:
    op.drop_index(op.f('ix_run_builds_build_id'), table_name='run_builds')
    op.drop_index(op.f('ix_run_builds_run_no'), table_name='run_builds')
    op.drop_table('run_builds')
