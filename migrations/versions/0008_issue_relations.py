"""issue relations: blocks, related, duplicate (ADR 0204, issue 0193)

Additive only: one new table. Legacy issue_dependencies are untouched.

Revision ID: 0008_issue_relations
Revises: 0007_comments
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_issue_relations"
down_revision = "0007_comments"
branch_labels = None
depends_on = None

GUARDED_TABLES = ("projects", "issues", "sprints", "issue_dependencies")


def _guarded_counts(bind) -> dict[str, int]:
    return {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar_one() for t in GUARDED_TABLES}


def upgrade() -> None:
    bind = op.get_bind()
    before = _guarded_counts(bind)
    op.create_table(
        "issue_relations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "related_issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("issue_id", "related_issue_id", "type", name="uq_issue_relations_edge"),
        sa.CheckConstraint("issue_id <> related_issue_id", name="ck_issue_relations_not_self"),
        sa.CheckConstraint("type IN ('blocks', 'related', 'duplicate')", name="ck_issue_relations_type"),
    )
    op.create_index("ix_issue_relations_issue_id", "issue_relations", ["issue_id"])
    op.create_index("ix_issue_relations_related_issue_id", "issue_relations", ["related_issue_id"])

    if _guarded_counts(bind) != before:  # ADR 0204: no migration changes existing rows
        raise RuntimeError(f"{revision} changed row counts: {before} -> {_guarded_counts(bind)}")


def downgrade() -> None:
    op.drop_index("ix_issue_relations_related_issue_id", table_name="issue_relations")
    op.drop_index("ix_issue_relations_issue_id", table_name="issue_relations")
    op.drop_table("issue_relations")
