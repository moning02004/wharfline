"""clusters, and a job's 배포 방식: jobs.deploy_kind (compose for every job there is) and jobs.kube.

Revision ID: c4d8f0a6e3b2
Revises: c6e1a4d8f702
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "c4d8f0a6e3b2"
down_revision = "c6e1a4d8f702"
branch_labels = None
depends_on = None

ENVELOPE_COMPLETE = (
    "(kek_id IS NULL AND wrapped_dek IS NULL AND nonce IS NULL AND ciphertext IS NULL) OR "
    "(kek_id IS NOT NULL AND wrapped_dek IS NOT NULL AND nonce IS NOT NULL AND ciphertext IS NOT NULL)"
)


def upgrade() -> None:
    op.create_table(
        "clusters",
        sa.Column("id", sa.String(32), nullable=False),
        sa.Column("ord", sa.Integer(), sa.Identity(), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("env", sa.String(16), nullable=False),
        sa.Column("server", sa.String(512), nullable=False),
        sa.Column("context", sa.String(255), nullable=False),
        sa.Column("auth", sa.String(16), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("checked_at", sa.Float(), nullable=True),
        sa.Column("seen_at", sa.Float(), nullable=True),
        sa.Column("error", sa.String(300), server_default="", nullable=False),
        sa.Column("fails", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("info", postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("kek_id", sa.String(32), nullable=True),
        sa.Column("wrapped_dek", sa.LargeBinary(), nullable=True),
        sa.Column("nonce", sa.LargeBinary(), nullable=True),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=True),
        sa.CheckConstraint(ENVELOPE_COMPLETE, name=op.f("ck_clusters_envelope_complete")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_clusters")),
        sa.UniqueConstraint("name", name=op.f("uq_clusters_name")),
    )
    op.add_column("jobs", sa.Column("deploy_kind", sa.String(16), server_default="compose", nullable=False))
    op.add_column("jobs", sa.Column("kube", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    """Kubernetes jobs can't be kept without these columns; their runs stay in the history."""
    op.execute("DELETE FROM jobs WHERE deploy_kind = 'kubernetes'")
    op.drop_column("jobs", "kube")
    op.drop_column("jobs", "deploy_kind")
    op.drop_table("clusters")
