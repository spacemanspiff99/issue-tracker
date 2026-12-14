"""uploads and attachments (ADR 0204, issue 0196)

Additive only: two new tables. File bytes live under UPLOAD_DIR, never in the database.

Revision ID: 0011_uploads
Revises: 0010_api_keys
Create Date: 2026-12-14 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_uploads"
down_revision = "0010_api_keys"
branch_labels = None
depends_on = None

GUARDED_TABLES = ("projects", "issues", "sprints", "issue_dependencies")


def _guarded_counts(bind) -> dict[str, int]:
    return {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar_one() for t in GUARDED_TABLES}


def upgrade() -> None:
    bind = op.get_bind()
    before = _guarded_counts(bind)
    op.create_table(
        "uploads",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(160), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("storage_path", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("status IN ('pending', 'stored')", name="ck_uploads_status"),
        sa.CheckConstraint("size > 0", name="ck_uploads_positive_size"),
    )
    op.create_index("ix_uploads_team_id", "uploads", ["team_id"])
    op.create_table(
        "attachments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(250), nullable=False),
        sa.Column("upload_uuid", sa.String(36), sa.ForeignKey("uploads.uuid", ondelete="RESTRICT"), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "(upload_uuid IS NULL AND url IS NOT NULL) OR (upload_uuid IS NOT NULL AND url IS NULL)",
            name="ck_attachments_target",
        ),
    )
    op.create_index("ix_attachments_issue_id", "attachments", ["issue_id"])
    if _guarded_counts(bind) != before:  # ADR 0204: no migration changes existing rows
        raise RuntimeError(f"{revision} changed row counts: {before} -> {_guarded_counts(bind)}")


def downgrade() -> None:
    op.drop_index("ix_attachments_issue_id", table_name="attachments")
    op.drop_table("attachments")
    op.drop_index("ix_uploads_team_id", table_name="uploads")
    op.drop_table("uploads")
