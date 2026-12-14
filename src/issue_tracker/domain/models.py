from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from issue_tracker.domain.enums import IssueStatus, SprintStatus, TaskStatus


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, object]: JSON()}


def now_column() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def new_uuid() -> str:
    return str(uuid4())


# Workflow state types (ADR 0204). Order is Linear's display order.
WORKFLOW_STATE_TYPES = ("triage", "backlog", "unstarted", "started", "completed", "canceled", "duplicate")


class Team(Base):
    """A Linear-mode team (ADR 0204). Owns workflow states and a team-wide issue number."""

    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    key: Mapped[str] = mapped_column(String(20), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    next_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    default_state_id: Mapped[int | None] = mapped_column(
        ForeignKey("workflow_states.id", ondelete="SET NULL", use_alter=True, name="fk_teams_default_state")
    )
    created_at: Mapped[datetime] = now_column()

    states: Mapped[list[WorkflowState]] = relationship(
        back_populates="team", cascade="all, delete", foreign_keys="WorkflowState.team_id"
    )
    default_state: Mapped[WorkflowState | None] = relationship(foreign_keys=[default_state_id], post_update=True)

    __table_args__ = (CheckConstraint("next_number > 0", name="ck_teams_positive_next_number"),)


class WorkflowState(Base):
    __tablename__ = "workflow_states"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    position: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    color: Mapped[str] = mapped_column(String(20), default="#95a2b3", nullable=False)

    team: Mapped[Team] = relationship(back_populates="states", foreign_keys=[team_id])

    __table_args__ = (
        UniqueConstraint("team_id", "name", name="uq_workflow_states_team_name"),
        CheckConstraint(
            "type IN ('triage', 'backlog', 'unstarted', 'started', 'completed', 'canceled', 'duplicate')",
            name="ck_workflow_states_type",
        ),
    )


class Label(Base):
    """A team-scoped issue label (ADR 0204, issue 0191). Names are unique per team, ignoring case."""

    __tablename__ = "labels"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    color: Mapped[str] = mapped_column(String(20), default="#95a2b3", nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = now_column()

    team: Mapped[Team] = relationship()

    __table_args__ = (Index("uq_labels_team_lower_name", "team_id", func.lower(name), unique=True),)


class IssueLabelLink(Base):
    __tablename__ = "issue_label_links"

    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), primary_key=True)
    label_id: Mapped[int] = mapped_column(ForeignKey("labels.id", ondelete="CASCADE"), primary_key=True)

    issue: Mapped[Issue] = relationship(back_populates="label_links")
    label: Mapped[Label] = relationship()


COMMENT_AUTHOR_KINDS = ("user", "api_key", "bot")


def utc_now() -> datetime:
    return datetime.now(UTC)


class Comment(Base):
    """An issue comment (ADR 0204, issue 0192). Append-only; edits keep the old body in issue_events."""

    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=False, index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    author_name: Mapped[str] = mapped_column(String(120), nullable=False)
    # Python-side timestamps keep sub-second order on every backend.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    issue: Mapped[Issue] = relationship()

    __table_args__ = (
        CheckConstraint("author_kind IN ('user', 'api_key', 'bot')", name="ck_comments_author_kind"),
    )


class ProjectMilestone(Base):
    """A project milestone (ADR 0204, issue 0194). Names are unique per project, case-sensitive."""

    __tablename__ = "project_milestones"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    target_date: Mapped[date | None] = mapped_column(Date)
    sort_order: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    created_at: Mapped[datetime] = now_column()

    project: Mapped[Project] = relationship()

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_project_milestones_project_name"),)


# Matches vibecoding scripts/linear.py _INITIATIVE_STATUSES.
INITIATIVE_STATUSES = ("Proposed", "Planned", "Active", "Completed", "Canceled")


class Initiative(Base):
    __tablename__ = "initiatives"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255))
    content: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="Planned", nullable=False)
    target_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = now_column()

    projects: Mapped[list[Project]] = relationship(secondary="initiative_projects", order_by="Project.name")

    __table_args__ = (
        CheckConstraint(
            "status IN ('Proposed', 'Planned', 'Active', 'Completed', 'Canceled')", name="ck_initiatives_status"
        ),
    )


class InitiativeProject(Base):
    __tablename__ = "initiative_projects"

    initiative_id: Mapped[int] = mapped_column(ForeignKey("initiatives.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)


class ApiKey(Base):
    """A team-scoped API key (ADR 0204, issue 0187). Only the SHA-256 digest is stored.

    Never exported: recovery bundles and JSON exports exclude this table.
    """

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    prefix: Mapped[str] = mapped_column(String(8), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    created_at: Mapped[datetime] = now_column()
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    team: Mapped[Team] = relationship()


UPLOAD_STATUSES = ("pending", "stored")


class Upload(Base):
    """A team-scoped file upload (ADR 0204 §3-4, issue 0196).

    Created pending by fileUpload; the signed PUT stores the bytes once and marks it stored. The
    file lives at UPLOAD_DIR/storage_path, where storage_path is derived from the uuid only, so a
    client filename never reaches the filesystem. Asset URLs are built at render time.
    """

    __tablename__ = "uploads"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), nullable=False, index=True)
    filename: Mapped[str] = mapped_column(String(160), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    storage_path: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = now_column()

    team: Mapped[Team] = relationship()

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'stored')", name="ck_uploads_status"),
        CheckConstraint("size > 0", name="ck_uploads_positive_size"),
    )


class Attachment(Base):
    """An issue attachment (ADR 0204 §3, issue 0196): one of this tracker's uploads, or an external URL."""

    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(250), nullable=False)
    upload_uuid: Mapped[str | None] = mapped_column(ForeignKey("uploads.uuid", ondelete="RESTRICT"))
    url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = now_column()

    issue: Mapped[Issue] = relationship()
    upload: Mapped[Upload | None] = relationship()

    __table_args__ = (
        CheckConstraint(
            "(upload_uuid IS NULL AND url IS NOT NULL) OR (upload_uuid IS NOT NULL AND url IS NULL)",
            name="ck_attachments_target",
        ),
    )


RELATION_TYPES = ("blocks", "related", "duplicate")


class IssueRelation(Base):
    """A Linear issue relation (ADR 0204, issue 0193). issue_id is the source, related_issue_id the target.

    blocks: source blocks target. duplicate: source is a duplicate of target. related: symmetric in
    meaning, stored once as created.
    """

    __tablename__ = "issue_relations"

    id: Mapped[int] = mapped_column(primary_key=True)
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"), nullable=False, index=True)
    related_issue_id: Mapped[int] = mapped_column(
        ForeignKey("issues.id", ondelete="CASCADE"), nullable=False, index=True
    )
    type: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = now_column()

    issue: Mapped[Issue] = relationship(foreign_keys=[issue_id])
    related_issue: Mapped[Issue] = relationship(foreign_keys=[related_issue_id])

    __table_args__ = (
        UniqueConstraint("issue_id", "related_issue_id", "type", name="uq_issue_relations_edge"),
        CheckConstraint("issue_id <> related_issue_id", name="ck_issue_relations_not_self"),
        CheckConstraint("type IN ('blocks', 'related', 'duplicate')", name="ck_issue_relations_type"),
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, nullable=False, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = now_column()


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    repo_url: Mapped[str | None] = mapped_column(String(500))
    default_branch: Mapped[str] = mapped_column(String(80), default="main", nullable=False)
    tracker_path_hint: Mapped[str | None] = mapped_column(String(500))
    rules_path_hint: Mapped[str | None] = mapped_column(String(500))
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    next_sequence: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    # NULL for legacy projects; set for Linear-mode projects (ADR 0204).
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = now_column()

    team: Mapped[Team | None] = relationship()
    categories: Mapped[list[Category]] = relationship(back_populates="project", cascade="all, delete")
    issues: Mapped[list[Issue]] = relationship(back_populates="project", cascade="all, delete")
    sprints: Mapped[list[Sprint]] = relationship(back_populates="project", cascade="all, delete")


class ProjectSetting(Base):
    __tablename__ = "project_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(120), nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_project_settings_key"),)


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    key: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    checklist: Mapped[str] = mapped_column(Text, nullable=False)

    project: Mapped[Project] = relationship(back_populates="categories")
    issues: Mapped[list[Issue]] = relationship(back_populates="category")

    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_categories_project_key"),)


class Issue(Base):
    __tablename__ = "issues"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    slug: Mapped[str] = mapped_column(String(220), nullable=False)
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    status: Mapped[IssueStatus] = mapped_column(
        SAEnum(IssueStatus, native_enum=False, validate_strings=True, create_constraint=True),
        default=IssueStatus.BACKLOG,
        nullable=False,
    )
    priority: Mapped[str] = mapped_column(String(40), default="normal", nullable=False)
    labels: Mapped[dict[str, object]] = mapped_column(default=dict, nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"))
    summary: Mapped[str | None] = mapped_column(Text)
    proposed_approach: Mapped[str | None] = mapped_column(Text)
    acceptance_criteria: Mapped[str] = mapped_column(Text, nullable=False)
    originating_llm: Mapped[str | None] = mapped_column(String(120))
    closed_by: Mapped[str | None] = mapped_column(String(120))
    close_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = now_column()
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # ADR 0204. uuid and updated_at exist for every issue; the rest are set only for issues in
    # Linear-mode projects (team_id, number and state_id are all NULL or all set).
    uuid: Mapped[str] = mapped_column(String(36), unique=True, nullable=False, default=new_uuid)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id", ondelete="RESTRICT"))
    number: Mapped[int | None] = mapped_column(Integer)
    state_id: Mapped[int | None] = mapped_column(ForeignKey("workflow_states.id", ondelete="RESTRICT"))
    description: Mapped[str | None] = mapped_column(Text)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"))
    sort_order: Mapped[float] = mapped_column(Float, default=0.0, server_default="0", nullable=False)
    milestone_id: Mapped[int | None] = mapped_column(ForeignKey("project_milestones.id", ondelete="SET NULL"))
    milestone: Mapped[ProjectMilestone | None] = relationship(foreign_keys=[milestone_id])

    project: Mapped[Project] = relationship(back_populates="issues")
    category: Mapped[Category | None] = relationship(back_populates="issues")
    team: Mapped[Team | None] = relationship(foreign_keys=[team_id])
    state: Mapped[WorkflowState | None] = relationship(foreign_keys=[state_id])
    parent: Mapped[Issue | None] = relationship(
        remote_side=[id], foreign_keys=[parent_id], back_populates="children"
    )
    children: Mapped[list[Issue]] = relationship(
        foreign_keys=[parent_id], back_populates="parent", order_by="Issue.number"
    )
    # Team labels (ADR 0204). Named label_links because Issue.labels is the legacy JSON bag.
    label_links: Mapped[list[IssueLabelLink]] = relationship(
        back_populates="issue", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("project_id", "sequence", name="uq_issues_project_sequence"),
        UniqueConstraint("project_id", "slug", name="uq_issues_project_slug"),
        UniqueConstraint("team_id", "number", name="uq_issues_team_number"),
        CheckConstraint("sequence > 0", name="ck_issues_positive_sequence"),
        CheckConstraint(
            "(team_id IS NULL AND number IS NULL AND state_id IS NULL)"
            " OR (team_id IS NOT NULL AND number IS NOT NULL AND state_id IS NOT NULL)",
            name="ck_issues_linear_fields",
        ),
    )


class IssueDependency(Base):
    __tablename__ = "issue_dependencies"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    blocker_issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    blocked_issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = now_column()

    blocker: Mapped[Issue] = relationship(foreign_keys=[blocker_issue_id])
    blocked: Mapped[Issue] = relationship(foreign_keys=[blocked_issue_id])

    __table_args__ = (
        UniqueConstraint("blocker_issue_id", "blocked_issue_id", name="uq_issue_dependency_edge"),
        CheckConstraint("blocker_issue_id <> blocked_issue_id", name="ck_issue_dependency_not_self"),
    )


class IssueEvent(Base):
    __tablename__ = "issue_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str | None] = mapped_column(String(120))
    created_at: Mapped[datetime] = now_column()


class Sprint(Base):
    __tablename__ = "sprints"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    slug: Mapped[str] = mapped_column(String(220), nullable=False)
    goal: Mapped[str] = mapped_column(String(240), nullable=False)
    context: Mapped[str | None] = mapped_column(Text)
    status: Mapped[SprintStatus] = mapped_column(
        SAEnum(SprintStatus, native_enum=False, validate_strings=True, create_constraint=True),
        default=SprintStatus.PLANNED,
        nullable=False,
    )
    next_sprint_id: Mapped[int | None] = mapped_column(ForeignKey("sprints.id"))
    created_at: Mapped[datetime] = now_column()
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    project: Mapped[Project] = relationship(back_populates="sprints")
    issues: Mapped[list[SprintIssue]] = relationship(back_populates="sprint", cascade="all, delete")

    __table_args__ = (
        UniqueConstraint("project_id", "sequence", name="uq_sprints_project_sequence"),
        UniqueConstraint("project_id", "slug", name="uq_sprints_project_slug"),
        CheckConstraint("sequence > 0", name="ck_sprints_positive_sequence"),
    )


class SprintIssue(Base):
    __tablename__ = "sprint_issues"

    id: Mapped[int] = mapped_column(primary_key=True)
    sprint_id: Mapped[int] = mapped_column(ForeignKey("sprints.id", ondelete="CASCADE"))
    issue_id: Mapped[int] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    phase: Mapped[str | None] = mapped_column(String(80))
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[TaskStatus] = mapped_column(
        SAEnum(TaskStatus, native_enum=False, validate_strings=True, create_constraint=True),
        default=TaskStatus.TODO,
        nullable=False,
    )

    sprint: Mapped[Sprint] = relationship(back_populates="issues")
    issue: Mapped[Issue] = relationship()

    __table_args__ = (UniqueConstraint("sprint_id", "issue_id", name="uq_sprint_issues"),)


class SprintTask(Base):
    __tablename__ = "sprint_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    sprint_id: Mapped[int] = mapped_column(ForeignKey("sprints.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(240), nullable=False)
    model: Mapped[str | None] = mapped_column(String(120))
    phase: Mapped[str | None] = mapped_column(String(80))
    file_slug: Mapped[str | None] = mapped_column(String(220))
    status: Mapped[TaskStatus] = mapped_column(
        SAEnum(TaskStatus, native_enum=False, validate_strings=True, create_constraint=True),
        default=TaskStatus.TODO,
        nullable=False,
    )
    parallel_group: Mapped[str | None] = mapped_column(String(80))
    stop_handoff: Mapped[str | None] = mapped_column(Text)


class LinkedPR(Base):
    __tablename__ = "linked_prs"

    id: Mapped[int] = mapped_column(primary_key=True)
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="CASCADE"))
    sprint_id: Mapped[int | None] = mapped_column(ForeignKey("sprints.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(String(80), default="github", nullable=False)
    repo: Mapped[str] = mapped_column(String(240), nullable=False)
    pr_number: Mapped[int | None] = mapped_column(Integer)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    merge_status: Mapped[str | None] = mapped_column(String(80))


class IssueLogEntry(Base):
    __tablename__ = "issue_log_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"))
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"))
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    prevention_added: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = now_column()


class GuidanceSource(Base):
    __tablename__ = "guidance_sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    repo_url: Mapped[str] = mapped_column(String(500), nullable=False)
    default_branch: Mapped[str] = mapped_column(String(120), default="main", nullable=False)
    vibecoding_target_path: Mapped[str | None] = mapped_column(String(500))
    tracked_paths: Mapped[dict[str, object]] = mapped_column(default=dict, nullable=False)
    scan_status: Mapped[str] = mapped_column(String(80), default="not-scanned", nullable=False)
    created_at: Mapped[datetime] = now_column()

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_guidance_sources_project_name"),)


class GuidanceBranch(Base):
    __tablename__ = "guidance_branches"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("guidance_sources.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(80))
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    scan_status: Mapped[str] = mapped_column(String(80), default="not-scanned", nullable=False)
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (UniqueConstraint("source_id", "name", name="uq_guidance_branches_source_name"),)


class GuidanceSnapshot(Base):
    __tablename__ = "guidance_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("guidance_sources.id", ondelete="CASCADE"))
    branch_name: Mapped[str] = mapped_column(String(160), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(80))
    path: Mapped[str] = mapped_column(String(600), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    scan_status: Mapped[str] = mapped_column(String(80), default="ok", nullable=False)
    actor: Mapped[str | None] = mapped_column(String(160))
    scanned_at: Mapped[datetime] = now_column()

    __table_args__ = (
        UniqueConstraint("source_id", "branch_name", "path", "content_hash", name="uq_guidance_snapshot_hash"),
    )


class GuidanceDrift(Base):
    __tablename__ = "guidance_drifts"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    source_id: Mapped[int | None] = mapped_column(ForeignKey("guidance_sources.id", ondelete="CASCADE"))
    left_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("guidance_snapshots.id", ondelete="SET NULL"))
    right_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("guidance_snapshots.id", ondelete="SET NULL"))
    path: Mapped[str] = mapped_column(String(600), nullable=False)
    drift_type: Mapped[str] = mapped_column(String(80), nullable=False)
    severity: Mapped[str] = mapped_column(String(40), default="normal", nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    recommended_action: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(80), default="open", nullable=False)
    created_at: Mapped[datetime] = now_column()


class GuidanceSyncProposal(Base):
    __tablename__ = "guidance_sync_proposals"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    drift_id: Mapped[int | None] = mapped_column(ForeignKey("guidance_drifts.id", ondelete="SET NULL"))
    issue_id: Mapped[int | None] = mapped_column(ForeignKey("issues.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(80), default="draft", nullable=False)
    owner: Mapped[str | None] = mapped_column(String(160))
    verification_command: Mapped[str | None] = mapped_column(Text)
    approval_text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = now_column()


class GuidanceSyncRun(Base):
    __tablename__ = "guidance_sync_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    proposal_id: Mapped[int | None] = mapped_column(ForeignKey("guidance_sync_proposals.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(80), nullable=False)
    logs: Mapped[str | None] = mapped_column(Text)
    pr_url: Mapped[str | None] = mapped_column(String(500))
    branch_name: Mapped[str | None] = mapped_column(String(240))
    commit_sha: Mapped[str | None] = mapped_column(String(80))
    verification_status: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = now_column()


class GuidanceAuditEntry(Base):
    __tablename__ = "guidance_audit_entries"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str | None] = mapped_column(String(160))
    related_type: Mapped[str | None] = mapped_column(String(80))
    related_id: Mapped[int | None] = mapped_column(Integer)
    details: Mapped[dict[str, object]] = mapped_column(default=dict, nullable=False)
    created_at: Mapped[datetime] = now_column()


class GuidanceIngestedEvent(Base):
    __tablename__ = "guidance_ingested_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    repo: Mapped[str] = mapped_column(String(240), nullable=False)
    branch: Mapped[str] = mapped_column(String(160), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(80), nullable=False)
    path_set_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    status: Mapped[str] = mapped_column(String(80), default="received", nullable=False)
    created_at: Mapped[datetime] = now_column()

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "repo",
            "branch",
            "commit_sha",
            "path_set_hash",
            name="uq_guidance_event_dedupe",
        ),
    )


class AppSetting(Base):
    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    value: Mapped[str] = mapped_column(Text, nullable=False)
