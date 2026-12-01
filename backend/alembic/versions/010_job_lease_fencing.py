"""Add lease and fencing token columns to background_jobs

Revision ID: 010_job_lease_fencing
Revises: 009_active_job_unique_index
Create Date: 2026-11-23 14:36:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "010_job_lease_fencing"
down_revision: Union[str, None] = "009_active_job_unique_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("background_jobs", sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("background_jobs", sa.Column("worker_token", sa.String(36), nullable=True))
    op.create_index("ix_background_jobs_worker_token", "background_jobs", ["worker_token"])


def downgrade() -> None:
    op.drop_index("ix_background_jobs_worker_token", table_name="background_jobs")
    op.drop_column("background_jobs", "worker_token")
    op.drop_column("background_jobs", "last_heartbeat_at")
