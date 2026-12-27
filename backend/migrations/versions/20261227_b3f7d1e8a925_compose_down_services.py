"""Compose deploys: 내리고 올릴지, 올린 뒤 지켜보기, and what became of each service.

jobs.up_mode: "down" takes everything down first; NULL replaces what changed, as before.
jobs.watch: seconds to keep an eye on the containers after a deploy, 0 is off; NULL is the default (app/composestate.py).
runs.up_mode: how this run went (it can differ from the job's for one run); NULL for runs from before, and jobs without compose.
runs.services: the state of each service when the run ended, with the last log lines when it failed.

Revision ID: b3f7d1e8a925
Revises: d9b2e7c5a1f4
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "b3f7d1e8a925"
down_revision = "d9b2e7c5a1f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")  # give up rather than hold everyone up behind a long query
    op.add_column("jobs", sa.Column("up_mode", sa.String(16), nullable=True))
    op.add_column("jobs", sa.Column("watch", sa.Integer(), nullable=True))
    op.add_column("runs", sa.Column("up_mode", sa.String(16), nullable=True))
    op.add_column("runs", sa.Column("services", postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column("runs", "services")
    op.drop_column("runs", "up_mode")
    op.drop_column("jobs", "watch")
    op.drop_column("jobs", "up_mode")
