"""MCP tools with Linear's MCP tool names and argument keys (ADR 0204 §6, issue 0200).

They call the same services as GraphQL and never touch the ORM. stdio MCP has full access, so no
team scope is applied; only Linear-mode projects and issues are visible. Writes record ``mcp``.

Parameters typed exactly ``str`` (even with a None default) are deliberate: FastMCP parses any other
string argument as JSON, which would corrupt a title or description such as ``{"a": 1}``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Annotated, Literal

from graphql import GraphQLError
from pydantic import Field

from issue_tracker.config import get_settings
from issue_tracker.domain.linear import stored_to_priority
from issue_tracker.graphql.scalars import parse_datetime_or_duration, serialize_datetime
from issue_tracker.services.comments import CommentService, comment_url
from issue_tracker.services.issue_search import IssueSearchService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.pagination import as_utc, paginate
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService, identifier, project_public_id
from issue_tracker.services.text_loading import defer_large_text
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import MAX_ISSUE_LABELS

ACTOR = "mcp"
MAX_REFS = 50  # identifiers per relation argument in one save_issue

LIST_ISSUE_FIELDS = ("identifier", "title", "state", "priority", "url")
ISSUE_FIELDS = (
    *("identifier", "title", "description", "state", "priority", "url", "project", "labels"),
    *("milestone", "parentId", "createdAt", "updatedAt", "relations"),
)

Priority = Annotated[int, Field(ge=0, le=4)]
Refs = Annotated[list[str], Field(max_length=MAX_REFS)]


# -- reads -----------------------------------------------------------------------------------------


def list_teams(session):
    """List teams."""
    return [{"id": t.uuid, "key": t.key, "name": t.name} for t in TeamService(session).list_teams()]


def list_projects(session, team: str = None, query: str = None, limit: Annotated[int, Field(ge=1, le=100)] = 20):
    """List projects. query matches part of the name."""
    service = TeamService(session)
    needle = (query or "").lower()
    rows = [
        (project, t.key)
        for t in _teams(session, team)
        for project in service.list_projects(t.id)
        if needle in project.name.lower()
    ]
    rows.sort(key=lambda row: (row[0].name.lower(), row[0].id))
    return [{"id": project_public_id(p), "name": p.name, "team": key} for p, key in rows[:limit]]


def list_issues(
    session,
    team: str = None,
    project: str = None,
    query: str = None,
    state: str = None,
    label: str = None,
    priority: Priority | None = None,
    createdAt: str = None,
    updatedAt: str = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
    cursor: str = None,
    fields: list[str] | None = None,
    includeArchived: bool = False,
):
    """List issues, newest first, without descriptions. createdAt/updatedAt mean "since" (-P7D or
    a date). team or project is required when there are several teams. includeArchived is ignored."""
    _check_fields(fields, LIST_ISSUE_FIELDS)
    defer_large_text(session)  # no description is returned, so none is read
    teams = _teams(session, team)
    project_row = None
    if project is not None:
        project_row = _project(session, project, team)
        teams = [project_row.team]
    if not teams:
        return {"issues": [], "nextCursor": None}
    if len(teams) > 1:
        raise DomainError("team or project is required when there is more than one team")
    (only,) = teams

    where: dict[str, object] = {}
    if query is not None:
        where["title"] = {"containsIgnoreCase": query}
    if state is not None:
        where["state"] = {"name": {"eq": TeamService(session).get_state(only.id, state).name}}
    if label is not None:
        where["labels"] = {"name": {"eq": LabelService(session).get(only.id, label).name}}
    if priority is not None:
        where["priority"] = {"eq": priority}
    for name, value in (("createdAt", createdAt), ("updatedAt", updatedAt)):
        if value is not None:
            where[name] = {"gte": _since(name, value)}
    page = IssueSearchService(session).search(
        only.id,
        issue_filter=where,
        first=limit,
        after=cursor,
        project_id=project_row.id if project_row is not None else None,
    )
    return {
        "issues": [
            _narrow(
                {
                    "identifier": identifier(issue),
                    "title": issue.title,
                    "state": issue.state.name,
                    "priority": stored_to_priority(issue.priority),
                    "url": _url(issue),
                },
                fields,
            )
            for issue in page.issues
        ],
        "nextCursor": page.cursors[-1] if page.has_next else None,
    }


def get_issue(session, id: str, includeRelations: bool = False, fields: list[str] | None = None):
    """Get one issue by identifier (WEA-9001) or uuid, with its full description. No comments."""
    _check_fields(fields, ISSUE_FIELDS)
    issue = _issue(session, id)
    out = {
        "identifier": identifier(issue),
        "title": issue.title,
        "description": issue.description,
        "state": issue.state.name,
        "priority": stored_to_priority(issue.priority),
        "url": _url(issue),
        "project": issue.project.name,
        "labels": [label.name for label in LabelService(session).issue_labels(issue)],
        "milestone": issue.milestone.name if issue.milestone else None,
        "parentId": identifier(issue.parent) if issue.parent else None,
        "createdAt": serialize_datetime(issue.created_at),
        "updatedAt": serialize_datetime(issue.updated_at),
    }
    if includeRelations:
        out["relations"] = _relations(session, issue.id)
    return _narrow(out, fields)


def list_comments(
    session,
    issueId: str,
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
    orderBy: Literal["createdAt", "updatedAt"] = "createdAt",
    cursor: str = None,
):
    """List an issue's comments with complete bodies, newest first."""
    issue = _issue(session, issueId)
    service = CommentService(session)
    if orderBy == "createdAt":
        page = service.list(issue.id, limit, cursor)
        comments, next_cursor = page.comments, page.next_cursor
    else:  # as GraphQL orders comments by updatedAt
        every = service.for_issues([issue.id], team_id=issue.team_id)[issue.id]
        page = paginate(every, lambda c: (as_utc(c.updated_at), c.id), limit, cursor)
        comments, next_cursor = page.items, page.cursors[-1] if page.has_next else None
    return {
        "comments": [
            {"id": c.uuid, "createdAt": serialize_datetime(c.created_at), "author": c.author_name, "body": c.body}
            for c in comments
        ],
        "nextCursor": next_cursor,
    }


def list_milestones(session, project: str):
    """List a project's milestones."""
    milestones = MilestoneService(session).list(_project(session, project).id)
    return [
        {"id": m.uuid, "name": m.name, "targetDate": m.target_date.isoformat() if m.target_date else None}
        for m in milestones
    ]


# -- writes ----------------------------------------------------------------------------------------


def save_issue(
    session,
    id: str = None,
    team: str = None,
    project: str = None,
    title: str = None,
    description: str = None,
    priority: Priority | None = None,
    state: str = None,
    labels: Annotated[list[str], Field(max_length=MAX_ISSUE_LABELS)] | None = None,
    milestone: str = None,
    parentId: str = None,
    relatedTo: Refs | None = None,
    blocks: Refs | None = None,
    blockedBy: Refs | None = None,
    removeBlocks: Refs | None = None,
):
    """Create an issue (no id; project and title required) or update one (id). labels replaces the
    set; relatedTo, blocks and blockedBy add relations; removeBlocks removes. All or nothing.
    patch is not supported: send the whole description."""
    issues = LinearIssueService(session)
    with _one_transaction(session):
        if id is None:
            if project is None:
                raise DomainError("project is required: every issue belongs to a project")
            if title is None:
                raise DomainError("title is required to create an issue")
            if removeBlocks:
                raise DomainError("removeBlocks needs the id of an existing issue")
            current = None
            project_row = _project(session, project, team)
            project_id, team_id = project_row.id, project_row.team_id
        else:
            current = _issue(session, id)
            project_id, team_id = current.project_id, current.team_id
            if team is not None and TeamService(session).get_team_ref(team).id != team_id:
                raise DomainError("An issue cannot be moved to another team")
            if project is not None and _project(session, project, team).id != project_id:
                raise DomainError("An issue cannot be moved to another project")

        changes: dict[str, object] = {}
        if title is not None:
            changes["title"] = title
        if description is not None:
            changes["description"] = description
        if priority is not None:
            changes["priority"] = priority
        if state is not None:
            changes["state_id"] = TeamService(session).get_state(team_id, state).id
        if labels is not None:
            changes["label_ids"] = [LabelService(session).get(team_id, name).id for name in labels]
        if milestone is not None:
            changes["milestone_id"] = MilestoneService(session).get_by_name(project_id, milestone).id
        if parentId is not None:
            changes["parent_id"] = _issue(session, parentId).id

        if current is None:
            issue = issues.create(project_id, changes.pop("title"), actor=ACTOR, **changes)
        else:
            _remove_blocks(session, current, removeBlocks or [])
            issue = issues.update(current.id, actor=ACTOR, **changes)

        relations = RelationService(session)
        for ref in relatedTo or []:
            relations.create(issue.id, _issue(session, ref).id, "related", ACTOR)
        for ref in blocks or []:
            relations.create(issue.id, _issue(session, ref).id, "blocks", ACTOR)
        for ref in blockedBy or []:
            relations.create(_issue(session, ref).id, issue.id, "blocks", ACTOR)
        result = {"identifier": identifier(issue), "url": _url(issue), "state": issue.state.name}
    return result


def save_comment(session, body: str, issueId: str = None, id: str = None):
    """Add a comment (issueId and body) or edit one (id and body)."""
    if (issueId is None) == (id is None):
        raise DomainError("Give issueId (new comment) or id (edit a comment), not both")
    service = CommentService(session)
    if id is None:
        comment = service.create(_issue(session, issueId).id, body, "user", ACTOR)
    else:
        comment = service.edit(id, body, ACTOR)
    return {"id": comment.uuid, "url": comment_url(comment)}


def save_milestone(session, project: str, name: str, description: str = None, id: str = None):
    """Create a project milestone, or update the one with this id."""
    project_row = _project(session, project)
    service = MilestoneService(session)
    if id is None:
        milestone = service.create(project_row.id, name, description)
    else:
        if service.get(id).project_id != project_row.id:
            raise DomainError("Milestone belongs to another project")
        changes = {} if description is None else {"description": description}
        milestone = service.update(id, name=name, **changes)
    return {"id": milestone.uuid, "name": milestone.name}


TOOLS = {
    fn.__name__: fn
    for fn in (
        list_teams,
        list_projects,
        list_issues,
        get_issue,
        save_issue,
        list_comments,
        save_comment,
        list_milestones,
        save_milestone,
    )
}


# -- helpers ---------------------------------------------------------------------------------------


@contextmanager
def _one_transaction(session) -> Iterator[None]:
    """Make one multi-part write atomic: the services' commits only flush until everything worked.

    A service that rolls back on its own also discards the whole write, and its error propagates.
    """
    session.commit = session.flush  # shadows Session.commit on this instance only
    try:
        yield
    except BaseException:
        del session.commit
        session.rollback()
        raise
    del session.commit
    session.commit()


def _teams(session, ref: str | None) -> list:
    service = TeamService(session)
    return service.list_teams() if ref is None else [service.get_team_ref(ref)]


def _project(session, ref: str, team: str | None = None):
    """A Linear project by name or id, in the given team or in any."""
    service = TeamService(session)
    matches = []
    for candidate in _teams(session, team):
        try:
            matches.append(service.get_project_ref(ref, team_id=candidate.id))
        except DomainError:
            continue
    exact = [p for p in matches if p.name == ref]
    if exact or len(matches) == 1:
        return (exact or matches)[0]
    where = f" in team {team[:20]}" if team is not None else ""
    raise DomainError(f"Project '{ref[:60]}' was not found{where}")


def _issue(session, ref: str):
    try:
        return LinearIssueService(session).resolve(ref)
    except DomainError:
        raise DomainError(f"Issue '{ref[:40]}' was not found") from None


def _remove_blocks(session, issue, refs: list[str]) -> None:
    service = RelationService(session)
    for ref in refs:
        target = _issue(session, ref)
        edge = next(
            (r for r in service.relations(issue.id) if r.type == "blocks" and r.related_issue_id == target.id), None
        )
        if edge is None:
            raise DomainError(f"{identifier(issue)} does not block {identifier(target)}")
        service.delete(edge.uuid, ACTOR)


def _relations(session, issue_id: int) -> dict[str, object]:
    service = RelationService(session)
    out = [(r.type, identifier(r.related_issue)) for r in service.relations(issue_id)]
    back = [(r.type, identifier(r.issue)) for r in service.inverse_relations(issue_id)]
    return {
        "blocks": [ref for kind, ref in out if kind == "blocks"],
        "blockedBy": [ref for kind, ref in back if kind == "blocks"],
        "relatedTo": list(dict.fromkeys(ref for kind, ref in out + back if kind == "related")),
        "duplicateOf": next((ref for kind, ref in out if kind == "duplicate"), None),
        "duplicatedBy": [ref for kind, ref in back if kind == "duplicate"],
    }


def _since(name: str, value: str) -> datetime:
    try:
        return parse_datetime_or_duration(value)
    except GraphQLError:
        raise DomainError(f"{name} must be a date like 2026-12-31 or a duration such as -P7D") from None


def _check_fields(fields: list[str] | None, known: tuple[str, ...]) -> None:
    """Unknown keys are ignored (Linear prompts name fields this tracker lacks), but not all of them."""
    if fields is not None and not set(fields) & set(known):
        raise DomainError(f"fields must name at least one of: {', '.join(known)}")


def _narrow(item: dict, fields: list[str] | None) -> dict:
    return item if fields is None else {key: value for key, value in item.items() if key in fields}


def _url(issue) -> str:
    return f"{get_settings().app_base_url.rstrip('/')}/i/{identifier(issue)}"
