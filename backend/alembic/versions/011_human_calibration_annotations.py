"""Add human_calibration_annotations table for durable empirical calibration

Revision ID: 011_human_calibration_annotations
Revises: 010_job_lease_fencing
Create Date: 2026-12-01 22:42:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "011_human_calibration_annotations"
down_revision: Union[str, None] = "010_job_lease_fencing"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "human_calibration_annotations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sample_id", sa.String(100), nullable=False),
        sa.Column("test_case_id", sa.String(100), nullable=False, server_default=""),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("target_language", sa.String(50), nullable=False),
        sa.Column("genre", sa.String(100), nullable=False),
        sa.Column("reference_script", sa.Text(), nullable=False),
        sa.Column("evaluator_id", sa.String(100), nullable=False),
        sa.Column("submitted_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("is_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("verifier_id", sa.String(100), nullable=True),
        sa.Column("verified_by_user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("verified_at", sa.String(64), nullable=True),
        sa.Column("verification_notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("rubric_version", sa.String(20), nullable=False, server_default="2.0.0"),
        sa.Column("evaluated_at", sa.String(64), nullable=False),
        sa.Column("dimension_scores", sa.JSON().with_variant(postgresql.JSONB, "postgresql"), nullable=False),
        sa.Column("dimension_rationales", sa.JSON().with_variant(postgresql.JSONB, "postgresql"), nullable=False),
        sa.Column("composite_score", sa.Float(), nullable=False),
        sa.Column("human_notes", sa.Text(), nullable=False, server_default=""),
    )
    op.create_index("ix_human_calib_sample_id", "human_calibration_annotations", ["sample_id"], unique=True)
    op.create_index("ix_human_calib_evaluator_id", "human_calibration_annotations", ["evaluator_id"])
    op.create_index("ix_human_calib_is_verified", "human_calibration_annotations", ["is_verified"])


def downgrade() -> None:
    op.drop_index("ix_human_calib_is_verified", table_name="human_calibration_annotations")
    op.drop_index("ix_human_calib_evaluator_id", table_name="human_calibration_annotations")
    op.drop_index("ix_human_calib_sample_id", table_name="human_calibration_annotations")
    op.drop_table("human_calibration_annotations")
