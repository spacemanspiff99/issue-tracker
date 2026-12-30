"""Search Linear issues with Linear's IssueFilter (ADR 0204 §4, issue 0197).

The filter is the dict shape Linear's GraphQL ``IssueFilter`` input takes, restricted to the fields
the committed SDL declares. Every field present is ANDed. The search is always confined to one
team: the caller's (an API key's team). References inside the filter (project, parent, milestone
ids) are resolved within that team only, so another team's ids simply match nothing.

Values are checked before they reach SQL: NUL bytes are refused, numbers outside INTEGER range
match nothing, and cursors are validated by services.pagination.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, exists, false, func, literal, or_, select, true
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from issue_tracker.domain.linear import PRIORITY_TO_STORED, STORED_TO_PRIORITY
from issue_tracker.domain.models import (
    Issue,
    IssueLabelLink,
    Label,
    Project,
    ProjectMilestone,
    Team,
    WorkflowState,
)
from issue_tracker.services.linear_filters import match_id, match_string
from issue_tracker.services.pagination import as_utc, decode_cursor, encode_cursor, page_size
from issue_tracker.services.teams import project_public_id
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import MAX_INT32, canonical_uuid

ORDER_FIELDS = {"createdAt": "created_at", "updatedAt": "updated_at"}


@dataclass(frozen=True)
class IssuePage:
    issues: list[Issue]
    cursors: list[str]
    has_next: bool
    has_previous: bool


def issue_cursor(issue: Issue, order_by: str = "createdAt") -> str:
    return encode_cursor(getattr(issue, ORDER_FIELDS.get(order_by, "created_at")), issue.id)


class IssueSearchService:
    def __init__(self, session: Session):
        self.session = session

    def search(
        self,
        team_id: int,
        *,
        issue_filter: Mapping[str, object] | None = None,
        order_by: str | None = None,
        first: int | None = None,
        after: str | None = None,
        project_id: int | None = None,
    ) -> IssuePage:
        team = self.session.get(Team, team_id)
        if team is None:
            raise DomainError("Team was not found")
        order_by = order_by or "createdAt"
        if order_by not in ORDER_FIELDS:
            raise DomainError("orderBy must be createdAt or updatedAt")
        size = page_size(first)
        column = getattr(Issue, ORDER_FIELDS[order_by])
        conditions: list[ColumnElement[bool]] = [Issue.team_id == team.id]
        if project_id is not None:
            conditions.append(Issue.project_id == project_id)
        if issue_filter:
            conditions.append(self._filter(team, issue_filter))
        if after:
            value, row_id = decode_cursor(after)
            if not isinstance(value, datetime):
                raise DomainError("Cursor is not valid")
            # Anchor on the cursor row's stored value when it still exists: comparing a column with
            # itself is exact on every backend (SQLite stores mixed timestamp precisions).
            stored = select(column).where(Issue.id == row_id, Issue.team_id == team.id).scalar_subquery()
            anchor = func.coalesce(stored, literal(self._bind_time(value), column.type))
            conditions.append(or_(column < anchor, and_(column == anchor, Issue.id < row_id)))
        stmt = select(Issue).where(*conditions).order_by(column.desc(), Issue.id.desc()).limit(size + 1)
        rows = list(self.session.scalars(stmt)) if size else []
        page = rows[:size]
        return IssuePage(page, [issue_cursor(issue, order_by) for issue in page], len(rows) > size, bool(after))

    def count(
        self, team_id: int, *, issue_filter: Mapping[str, object] | None = None, project_id: int | None = None
    ) -> int:
        """How many issues search() would return over all its pages (the web list's count)."""
        team = self.session.get(Team, team_id)
        if team is None:
            raise DomainError("Team was not found")
        conditions: list[ColumnElement[bool]] = [Issue.team_id == team.id]
        if project_id is not None:
            conditions.append(Issue.project_id == project_id)
        if issue_filter:
            conditions.append(self._filter(team, issue_filter))
        return self.session.scalar(select(func.count(Issue.id)).where(*conditions)) or 0

    # -- filter translation ------------------------------------------------------------------

    def _filter(self, team: Team, spec: Mapping[str, object]) -> ColumnElement[bool]:
        parts: list[ColumnElement[bool]] = []
        for field, value in spec.items():
            if value is None:
                continue
            if not isinstance(value, Mapping):
                raise DomainError(f"Filter field {field} is not valid")
            builder = getattr(self, f"_f_{field}", None)
            if builder is None:  # the SDL rejects unknown fields first; this is a second guard
                raise DomainError(f"Filter field {field} is not supported")
            parts.append(builder(team, value))
        return and_(true(), *parts)

    def _f_id(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        return _uuid_condition(Issue.uuid, comp)

    def _f_team(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        ok = True
        if comp.get("id") is not None:
            ok = ok and match_id(comp["id"], team.uuid)
        if comp.get("key") is not None:
            ok = ok and match_string(comp["key"], team.key)
        return true() if ok else false()

    def _f_number(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        parts = []
        if comp.get("eq") is not None:
            parts.append(_number_in(Issue.number, [comp["eq"]]))
        if comp.get("in") is not None:
            parts.append(_number_in(Issue.number, comp["in"]))
        return and_(true(), *parts)

    def _f_title(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        return _string_condition(Issue.title, comp)

    def _f_priority(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        parts = []
        if comp.get("eq") is not None:
            parts.append(Issue.priority.in_(_stored_priorities([comp["eq"]])))
        if comp.get("in") is not None:
            parts.append(Issue.priority.in_(_stored_priorities(comp["in"])))
        if comp.get("nin") is not None:
            parts.append(Issue.priority.not_in(_stored_priorities(comp["nin"])))
        if comp.get("null") is not None:
            parts.append(false() if comp["null"] else true())  # priority is never null (0 = none)
        return and_(true(), *parts)

    def _f_state(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        conds = []
        if comp.get("name") is not None:
            conds.append(_string_condition(WorkflowState.name, comp["name"]))
        if comp.get("type") is not None:
            conds.append(_string_condition(WorkflowState.type, comp["type"]))
        if not conds:
            return true()
        ids = select(WorkflowState.id).where(WorkflowState.team_id == team.id, *conds)
        return Issue.state_id.in_(ids)

    def _f_labels(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        """Linear's collection filter: the issue has at least one label matching the comparator."""
        if comp.get("name") is None:
            return true()
        return exists(
            select(IssueLabelLink.issue_id)
            .join(Label, IssueLabelLink.label_id == Label.id)
            .where(
                IssueLabelLink.issue_id == Issue.id,
                Label.team_id == team.id,
                _string_condition(Label.name, comp["name"]),
            )
        )

    def _f_project(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        parts = []
        if comp.get("id") is not None:
            projects = self.session.scalars(select(Project).where(Project.team_id == team.id))
            public = {project_public_id(p): p.id for p in projects}
            ids = {v: public[canonical_uuid(v)] for v in _id_values(comp["id"]) if canonical_uuid(v) in public}
            parts.append(_mapped_id_condition(Issue.project_id, comp["id"], ids, nullable=False))
        if comp.get("name") is not None:
            names = select(Project.id).where(Project.team_id == team.id, _string_condition(Project.name, comp["name"]))
            parts.append(Issue.project_id.in_(names))
        return and_(true(), *parts)

    def _f_parent(self, team: Team, comp: Mapping) -> ColumnElement[bool]:
        parts = []
        if comp.get("id") is not None:
            ids = {}
            for ref in _id_values(comp["id"]):
                parent = self._issue_ref(team, ref)
                if parent is not None:
                    ids[ref] = parent.id
            parts.append(_mapped_id_condition(Issue.parent_id, comp["id"], ids, nullable=True))
        if comp.get("null") is not None:
            parts.append(Issue.parent_id.is_(None) if comp["null"] else Issue.parent_id.is_not(None))
        return and_(true(), *parts)

    def _f_projectMilestone(self, team: Team, comp: Mapping) -> ColumnElement[bool]:  # noqa: N802
        team_milestones = select(ProjectMilestone.id).join(Project, ProjectMilestone.project_id == Project.id)
        team_milestones = team_milestones.where(Project.team_id == team.id)
        parts = []
        if comp.get("id") is not None:
            keys = {canonical_uuid(v): v for v in _id_values(comp["id"]) if canonical_uuid(v)}
            rows = self.session.execute(
                team_milestones.add_columns(ProjectMilestone.uuid).where(ProjectMilestone.uuid.in_(list(keys)))
            )
            ids = {keys[uuid]: row_id for row_id, uuid in rows}
            parts.append(_mapped_id_condition(Issue.milestone_id, comp["id"], ids, nullable=True))
        name = comp.get("name")
        if name is not None:
            if not isinstance(name, Mapping):
                raise DomainError("Filter field projectMilestone.name is not valid")
            positive = {k: v for k, v in name.items() if k in ("eq", "in", "startsWith") and v is not None}
            if positive:
                parts.append(
                    Issue.milestone_id.in_(team_milestones.where(_string_condition(ProjectMilestone.name, positive)))
                )
            for op, flipped in (("neq", "eq"), ("nin", "in")):
                if name.get(op) is not None:
                    excluded = team_milestones.where(_string_condition(ProjectMilestone.name, {flipped: name[op]}))
                    parts.append(or_(Issue.milestone_id.is_(None), Issue.milestone_id.not_in(excluded)))
            if name.get("null") is not None:
                parts.append(Issue.milestone_id.is_(None) if name["null"] else Issue.milestone_id.is_not(None))
        return and_(true(), *parts)

    def _f_updatedAt(self, team: Team, comp: Mapping) -> ColumnElement[bool]:  # noqa: N802
        return self._date_condition(Issue.updated_at, comp)

    def _f_createdAt(self, team: Team, comp: Mapping) -> ColumnElement[bool]:  # noqa: N802
        return self._date_condition(Issue.created_at, comp)

    def _date_condition(self, column, comp: Mapping) -> ColumnElement[bool]:
        parts = []
        for op in ("gte", "gt", "lte", "lt"):
            value = comp.get(op)
            if value is None:
                continue
            if not isinstance(value, datetime):
                raise DomainError(f"Date filter {op} must be a date, datetime or ISO 8601 duration")
            bound = literal(self._bind_time(value), column.type)
            parts.append(
                {"gte": column >= bound, "gt": column > bound, "lte": column <= bound, "lt": column < bound}[op]
            )
        return and_(true(), *parts)

    def _bind_time(self, value: datetime) -> datetime:
        value = as_utc(value)
        if self.session.get_bind().dialect.name == "sqlite":
            return value.replace(tzinfo=None)  # SQLite compares naive UTC text
        return value

    def _issue_ref(self, team: Team, ref: str) -> Issue | None:
        from issue_tracker.services.linear_issues import LinearIssueService

        try:
            return LinearIssueService(self.session).resolve(ref, team_id=team.id)
        except DomainError:
            return None


# -- comparator helpers -------------------------------------------------------------------------


def _strings(values: object) -> list[str]:
    if not isinstance(values, Sequence) or isinstance(values, str):
        raise DomainError("Filter list is not valid")
    out = []
    for value in values:
        if not isinstance(value, str):
            raise DomainError("Filter list is not valid")
        _no_nul(value)
        out.append(value)
    return out


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise DomainError("Filter values must not contain NUL bytes")
    return value


def _string_condition(column, comp: Mapping) -> ColumnElement[bool]:
    """StringComparator / NullableStringComparator over a column. Matching is case-sensitive,
    except eqIgnoreCase. startsWith compares a prefix by substring, so % and _ are literal."""
    parts: list[ColumnElement[bool]] = []
    for op, value in comp.items():
        if value is None:
            continue
        if op == "null":
            parts.append(column.is_(None) if value else column.is_not(None))
        elif op in ("in", "nin"):
            values = _strings(value)
            parts.append(column.in_(values) if op == "in" else or_(column.is_(None), column.not_in(values)))
        elif isinstance(value, str):
            _no_nul(value)
            if op == "eq":
                parts.append(column == value)
            elif op == "neq":
                parts.append(or_(column.is_(None), column != value))
            elif op == "startsWith":
                parts.append(func.substr(column, 1, len(value)) == value if value else column.is_not(None))
            elif op == "eqIgnoreCase":
                parts.append(func.lower(column) == value.lower())
            else:
                raise DomainError(f"String comparator {op} is not supported")
        else:
            raise DomainError(f"String comparator {op} is not valid")
    return and_(true(), *parts)


def _id_values(comp: Mapping) -> list[str]:
    values: list[str] = []
    for op in ("eq", "neq"):
        if comp.get(op) is not None:
            values.append(_no_nul(str(comp[op])))
    for op in ("in", "nin"):
        if comp.get(op) is not None:
            values.extend(_strings(comp[op]))
    return values


def _uuid_condition(column, comp: Mapping) -> ColumnElement[bool]:
    """IDComparator over a uuid column. A value that is not a uuid matches nothing."""
    parts = []
    for op, value in comp.items():
        if value is None:
            continue
        values = [value] if op in ("eq", "neq") else _strings(value)
        keys = [k for k in (canonical_uuid(_no_nul(str(v))) for v in values) if k]
        if op in ("eq", "in"):
            parts.append(column.in_(keys) if keys else false())
        elif op in ("neq", "nin"):
            parts.append(column.not_in(keys) if keys else true())
    return and_(true(), *parts)


def _mapped_id_condition(column, comp: Mapping, ids: dict[str, int], *, nullable: bool) -> ColumnElement[bool]:
    """IDComparator over a foreign key, with public ids already resolved (within the team) to row ids."""
    parts = []
    for op, value in comp.items():
        if value is None:
            continue
        values = [str(value)] if op in ("eq", "neq") else _strings(value)
        found = [ids[v] for v in values if v in ids]
        if op in ("eq", "in"):
            parts.append(column.in_(found) if found else false())
        elif op in ("neq", "nin"):
            negative = column.not_in(found) if found else true()
            parts.append(or_(column.is_(None), negative) if nullable else negative)
    return and_(true(), *parts)


def _number_in(column, values: object) -> ColumnElement[bool]:
    if not isinstance(values, Sequence) or isinstance(values, str):
        raise DomainError("Filter list is not valid")
    whole = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise DomainError("Number filter values must be numbers")
        if float(value).is_integer() and 0 < value <= MAX_INT32:  # INTEGER column: others match nothing
            whole.append(int(value))
    return column.in_(whole) if whole else false()


def _stored_priorities(values: object) -> list[str]:
    if not isinstance(values, Sequence) or isinstance(values, str):
        raise DomainError("Filter list is not valid")
    stored = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise DomainError("Priority filter values must be numbers")
        if float(value).is_integer() and int(value) in PRIORITY_TO_STORED:
            number = int(value)
            stored.extend(name for name, n in STORED_TO_PRIORITY.items() if n == number)
    return stored
