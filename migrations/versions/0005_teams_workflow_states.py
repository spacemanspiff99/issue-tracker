"""teams, workflow states and Linear-mode issue columns (ADR 0204, issue 0190)

Additive only. Legacy rows keep team_id/number/state_id NULL; every issue gains a uuid and an
updated_at (backfilled from created_at). The upgrade records row counts, every issue's status
and its labels JSON (which holds the legacy workflow_state) before it starts, and aborts if any
of them differ afterwards.

Revision ID: 0005_teams_workflow_states
Revises: 0004_cancelled_issue_status
Create Date: 2026-12-08 00:00:00.000000
"""

from __future__ import annotations

from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "0005_teams_workflow_states"
down_revision = "0004_cancelled_issue_status"
branch_labels = None
depends_on = None

GUARDED_TABLES = ("projects", "issues", "sprints", "sprint_issues", "issue_dependencies", "issue_events")


def _snapshot(bind) -> dict[str, object]:
    counts = {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar_one() for t in GUARDED_TABLES}
    issues = {
        row.id: (row.status, row.labels)
        for row in bind.execute(sa.text("SELECT id, status, CAST(labels AS TEXT) AS labels FROM issues"))
    }
    return {"counts": counts, "issues": issues}


def upgrade() -> None:
    bind = op.get_bind()
    before = _snapshot(bind)

    op.create_table(
        "teams",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("key", sa.String(20), nullable=False, unique=True),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("next_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("default_state_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("next_number > 0", name="ck_teams_positive_next_number"),
    )
    op.create_table(
        "workflow_states",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("position", sa.Float(), nullable=False, server_default="0"),
        sa.Column("color", sa.String(20), nullable=False, server_default="#95a2b3"),
        sa.UniqueConstraint("team_id", "name", name="uq_workflow_states_team_name"),
        sa.CheckConstraint(
            "type IN ('triage', 'backlog', 'unstarted', 'started', 'completed', 'canceled', 'duplicate')",
            name="ck_workflow_states_type",
        ),
    )
    op.create_foreign_key(
        "fk_teams_default_state", "teams", "workflow_states", ["default_state_id"], ["id"], ondelete="SET NULL"
    )

    op.add_column("projects", sa.Column("team_id", sa.Integer(), nullable=True))
    op.create_foreign_key("fk_projects_team", "projects", "teams", ["team_id"], ["id"], ondelete="RESTRICT")

    op.add_column("issues", sa.Column("uuid", sa.String(36), nullable=True))
    op.add_column("issues", sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("issues", sa.Column("team_id", sa.Integer(), nullable=True))
    op.add_column("issues", sa.Column("number", sa.Integer(), nullable=True))
    op.add_column("issues", sa.Column("state_id", sa.Integer(), nullable=True))
    op.add_column("issues", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("issues", sa.Column("parent_id", sa.Integer(), nullable=True))
    op.add_column("issues", sa.Column("sort_order", sa.Float(), nullable=False, server_default="0"))
    op.create_foreign_key("fk_issues_team", "issues", "teams", ["team_id"], ["id"], ondelete="RESTRICT")
    op.create_foreign_key(
        "fk_issues_state", "issues", "workflow_states", ["state_id"], ["id"], ondelete="RESTRICT"
    )
    op.create_foreign_key("fk_issues_parent", "issues", "issues", ["parent_id"], ["id"], ondelete="SET NULL")

    # Backfill: a uuid per issue, updated_at from created_at. No other column is written.
    for (issue_id,) in bind.execute(sa.text("SELECT id FROM issues")).all():
        bind.execute(sa.text("UPDATE issues SET uuid = :u WHERE id = :i"), {"u": str(uuid4()), "i": issue_id})
    bind.execute(sa.text("UPDATE issues SET updated_at = created_at"))
    op.alter_column("issues", "uuid", nullable=False)
    op.alter_column("issues", "updated_at", nullable=False, server_default=sa.func.now())
    op.create_unique_constraint("uq_issues_uuid", "issues", ["uuid"])
    op.create_unique_constraint("uq_issues_team_number", "issues", ["team_id", "number"])
    op.create_check_constraint(
        "ck_issues_linear_fields",
        "issues",
        "(team_id IS NULL AND number IS NULL AND state_id IS NULL)"
        " OR (team_id IS NOT NULL AND number IS NOT NULL AND state_id IS NOT NULL)",
    )

    after = _snapshot(bind)
    if after != before:
        changed = [t for t in GUARDED_TABLES if after["counts"][t] != before["counts"][t]]
        drifted = [i for i, v in before["issues"].items() if after["issues"].get(i) != v]
        raise RuntimeError(f"0005 changed existing data: counts={changed} issues={drifted[:20]}")


def downgrade() -> None:
    op.drop_constraint("ck_issues_linear_fields", "issues", type_="check")
    op.drop_constraint("uq_issues_team_number", "issues", type_="unique")
    op.drop_constraint("uq_issues_uuid", "issues", type_="unique")
    op.drop_constraint("fk_issues_parent", "issues", type_="foreignkey")
    op.drop_constraint("fk_issues_state", "issues", type_="foreignkey")
    op.drop_constraint("fk_issues_team", "issues", type_="foreignkey")
    for column in ("sort_order", "parent_id", "description", "state_id", "number", "team_id", "updated_at", "uuid"):
        op.drop_column("issues", column)
    op.drop_constraint("fk_projects_team", "projects", type_="foreignkey")
    op.drop_column("projects", "team_id")
    op.drop_constraint("fk_teams_default_state", "teams", type_="foreignkey")
    op.drop_table("workflow_states")
    op.drop_table("teams")
