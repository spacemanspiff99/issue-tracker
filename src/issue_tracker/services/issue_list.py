"""Filtered issue list and board columns for one Linear-mode project (issue 0188).

IssueListFilter is the URL form of the filters: it parses query parameters, produces the same
IssueFilter shape GraphQL uses (services.issue_search does the SQL), and writes itself back into a
URL. Issue 0206 extends it with grouping and saved views.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from urllib.parse import urlencode

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer

from issue_tracker.domain.models import Issue, Label, Project, WorkflowState
from issue_tracker.services.issue_search import IssueSearchService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.tracker import DomainError

PAGE_SIZE = 50
BOARD_COLUMN_LIMIT = 25


@dataclass(frozen=True)
class IssueListFilter:
    state: str = ""  # workflow state name
    label: str = ""  # label name
    priority: str = ""  # "0".."4", Linear's numbers
    milestone: str = ""  # milestone name

    def __post_init__(self) -> None:
        if self.priority not in ("", "0", "1", "2", "3", "4"):
            raise DomainError("Priority filter must be a number from 0 to 4")

    def issue_filter(self) -> dict[str, object]:
        spec: dict[str, object] = {}
        if self.state:
            spec["state"] = {"name": {"eq": self.state}}
        if self.label:
            spec["labels"] = {"name": {"eq": self.label}}
        if self.priority:
            spec["priority"] = {"eq": int(self.priority)}
        if self.milestone:
            spec["projectMilestone"] = {"name": {"eq": self.milestone}}
        return spec

    def url(self, path: str, after: str | None = None) -> str:
        params = [(key, value) for key, value in asdict(self).items() if value]
        if after:
            params.append(("after", after))
        return f"{path}?{urlencode(params)}" if params else path


@dataclass(frozen=True)
class IssueList:
    issues: list[Issue]
    labels: dict[int, list[Label]]
    total: int
    next_cursor: str | None


def list_issues(session: Session, project: Project, filters: IssueListFilter, after: str | None = None) -> IssueList:
    search = IssueSearchService(session)
    spec = filters.issue_filter()
    page = search.search(project.team_id, issue_filter=spec, project_id=project.id, first=PAGE_SIZE, after=after)
    labels = LabelService(session).labels_for_issues([i.id for i in page.issues], team_id=project.team_id)
    total = search.count(project.team_id, issue_filter=spec, project_id=project.id)
    return IssueList(page.issues, labels, total, page.cursors[-1] if page.has_next else None)


@dataclass(frozen=True)
class BoardColumn:
    state: WorkflowState
    issues: list[Issue]
    total: int


def board_columns(session: Session, project: Project) -> list[BoardColumn]:
    """One column per team state in position order, each capped at BOARD_COLUMN_LIMIT cards."""
    states = session.scalars(
        select(WorkflowState)
        .where(WorkflowState.team_id == project.team_id)
        .order_by(WorkflowState.position, WorkflowState.id)
    ).all()
    in_project = (Issue.project_id == project.id, Issue.team_id == project.team_id)
    totals = dict(
        session.execute(select(Issue.state_id, func.count(Issue.id)).where(*in_project).group_by(Issue.state_id)).all()
    )
    columns = []
    for state in states:
        cards = session.scalars(
            select(Issue)
            .options(defer(Issue.description), defer(Issue.acceptance_criteria))
            .where(*in_project, Issue.state_id == state.id)
            .order_by(Issue.sort_order, Issue.updated_at.desc(), Issue.id.desc())
            .limit(BOARD_COLUMN_LIMIT)
        ).all()
        columns.append(BoardColumn(state, list(cards), totals.get(state.id, 0)))
    return columns
