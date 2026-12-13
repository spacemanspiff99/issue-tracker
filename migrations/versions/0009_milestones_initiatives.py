"""project milestones, issues.milestone_id, initiatives (ADR 0204, issue 0194)

Additive only: three new tables and one nullable column. The legacy labels.milestone JSON value
is untouched.

Revision ID: 0009_milestones_initiatives
Revises: 0008_issue_relations
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_milestones_initiatives"
down_revision = "0008_issue_relations"
branch_labels = None
depends_on = None

GUARDED_TABLES = ("projects", "issues", "sprints", "issue_dependencies")


def _guarded_counts(bind) -> dict[str, int]:
    return {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar_one() for t in GUARDED_TABLES}


def upgrade() -> None:
    bind = op.get_bind()
    before = _guarded_counts(bind)
    op.create_table(
        "project_milestones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("target_date", sa.Date(), nullable=True),
        sa.Column("sort_order", sa.Float(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("project_id", "name", name="uq_project_milestones_project_name"),
    )
    op.add_column("issues", sa.Column("milestone_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_issues_milestone", "issues", "project_milestones", ["milestone_id"], ["id"], ondelete="SET NULL"
    )
    op.create_table(
        "initiatives",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("content", sa.Text(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="Planned"),
        sa.Column("target_date", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('Proposed', 'Planned', 'Active', 'Completed', 'Canceled')", name="ck_initiatives_status"
        ),
    )
    op.create_table(
        "initiative_projects",
        sa.Column(
            "initiative_id", sa.Integer(), sa.ForeignKey("initiatives.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
    )

    if _guarded_counts(bind) != before:  # ADR 0204: no migration changes existing rows
        raise RuntimeError(f"{revision} changed row counts: {before} -> {_guarded_counts(bind)}")


def downgrade() -> None:
    op.drop_table("initiative_projects")
    op.drop_table("initiatives")
    op.drop_constraint("fk_issues_milestone", "issues", type_="foreignkey")
    op.drop_column("issues", "milestone_id")
    op.drop_table("project_milestones")
