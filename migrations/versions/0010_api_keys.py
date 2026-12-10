"""team-scoped API keys (ADR 0204, issue 0187)

Additive only: one new table holding SHA-256 digests, never plaintext keys.

Revision ID: 0010_api_keys
Revises: 0009_milestones_initiatives
Create Date: 2026-12-10 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_api_keys"
down_revision = "0009_milestones_initiatives"
branch_labels = None
depends_on = None

GUARDED_TABLES = ("projects", "issues", "sprints", "issue_dependencies")


def _guarded_counts(bind) -> dict[str, int]:
    return {t: bind.execute(sa.text(f"SELECT count(*) FROM {t}")).scalar_one() for t in GUARDED_TABLES}


def upgrade() -> None:
    bind = op.get_bind()
    before = _guarded_counts(bind)
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("team_id", sa.Integer(), sa.ForeignKey("teams.id", ondelete="CASCADE"), nullable=False),
        sa.Column("prefix", sa.String(8), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("key_hash", name="uq_api_keys_key_hash"),
    )
    if _guarded_counts(bind) != before:  # ADR 0204: no migration changes existing rows
        raise RuntimeError(f"{revision} changed row counts: {before} -> {_guarded_counts(bind)}")


def downgrade() -> None:
    op.drop_table("api_keys")
