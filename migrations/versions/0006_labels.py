"""team labels and issue label links (ADR 0204, issue 0191)

Additive only: two new tables, no change to existing rows.

Revision ID: 0006_labels
Revises: 0005_teams_workflow_states
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_labels"
down_revision = "0005_teams_workflow_states"
branch_labels = None
depends_on = None

GUARDED_TABLES = ("projects", "issues", "sprints", "issue_dependencies")


def _guarded_counts(bind) -> dict[str, int]:
    return {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar_one() for t in GUARDED_TABLES}


def upgrade() -> None:
    bind = op.get_bind()
    before = _guarded_counts(bind)
    op.create_table(
        "labels",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("color", sa.String(20), nullable=False, server_default="#95a2b3"),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("uq_labels_team_lower_name", "labels", ["team_id", sa.text("lower(name)")], unique=True)
    op.create_table(
        "issue_label_links",
        sa.Column(
            "issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "label_id", sa.Integer(), sa.ForeignKey("labels.id", ondelete="CASCADE"), primary_key=True
        ),
    )

    if _guarded_counts(bind) != before:  # ADR 0204: no migration changes existing rows
        raise RuntimeError(f"{revision} changed row counts: {before} -> {_guarded_counts(bind)}")


def downgrade() -> None:
    op.drop_table("issue_label_links")
    op.drop_index("uq_labels_team_lower_name", table_name="labels")
    op.drop_table("labels")
