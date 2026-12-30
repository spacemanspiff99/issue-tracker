"""Resolvers for the Linear-compatible GraphQL subset (ADR 0204 §4, issue 0197).

Plain functions over the service layer only: this package never imports sqlalchemy,
issue_tracker.repositories or issue_tracker.domain.models (tests/unit/test_graphql_layering.py).
Every service call passes the key's team (``info.context.team_id``); nothing takes a team from
arguments. Objects reached through a relationship (an issue's state, parent or project) are in the
same team by the services' invariants, and are re-checked where an id is involved.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from graphql import GraphQLError, GraphQLResolveInfo, get_named_type
from graphql.execution.collect_fields import collect_sub_fields

from issue_tracker.domain.linear import PRIORITY_LABELS, stored_to_priority
from issue_tracker.graphql.context import MAX_RESPONSE_BYTES, GraphQLContext, ResponseTooLarge
from issue_tracker.services.comments import CommentService, comment_url
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.issue_search import IssueSearchService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_filters import match_id, match_string
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.pagination import Page, as_utc, paginate
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService, identifier, project_public_id
from issue_tracker.services.text_loading import load_text
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.uploads import AttachmentService, UploadService, attachment_url
from issue_tracker.services.validation import MAX_ISSUE_LABELS

Resolver = Callable[..., Any]

DEFAULT_LABEL_COLOR = "#95a2b3"
COMPLETED_TYPES = frozenset({"completed"})
CANCELED_TYPES = frozenset({"canceled", "duplicate"})


def not_found(what: str) -> GraphQLError:
    return GraphQLError(f"{what} was not found", extensions={"code": "NOT_FOUND"})


def _ctx(info: GraphQLResolveInfo) -> GraphQLContext:
    return info.context


def _lookup(what: str, call: Callable[[], Any]) -> Any:
    """Run a service lookup; any DomainError (unknown, malformed or another team's id) is NOT_FOUND."""
    try:
        return call()
    except DomainError:
        raise not_found(what) from None


def _connection(page: Page) -> dict:
    return {
        "nodes": page.items,
        "pageInfo": {
            "hasNextPage": page.has_next,
            "hasPreviousPage": page.has_previous,
            "startCursor": page.cursors[0] if page.cursors else None,
            "endCursor": page.cursors[-1] if page.cursors else None,
        },
    }


def _by_created(item: Any) -> tuple:
    return (as_utc(item.created_at), item.id)


# -- large text -------------------------------------------------------------------------------
#
# Services read no large text column for this API unless asked (text_loading.defer_large_text).
# Each connection asks for the columns the query selects, for its whole page at once.

TEXT_FIELDS = ("description", "body", "content")
# GraphQL fields that lead from a node to another object with text, and the attribute they read.
LINKED = {"parent": "parent", "issue": "issue", "relatedIssue": "related_issue", "projectMilestone": "milestone"}


def _subfields(info: GraphQLResolveInfo, graphql_type, field_nodes) -> dict:
    """{field name: (field type, field nodes)} selected under field_nodes; aliases are merged and
    fragments, @skip and @include are honoured, as execution does."""
    selected = collect_sub_fields(info.schema, info.fragments, info.variable_values, graphql_type, field_nodes)
    by_name: dict = {}
    for nodes in selected.values():
        name = nodes[0].name.value
        if name in graphql_type.fields:  # not __typename
            by_name.setdefault(name, (get_named_type(graphql_type.fields[name].type), []))[1].extend(nodes)
    return by_name


def _node_selection(info: GraphQLResolveInfo):
    """What the query selects on this connection's nodes: (node type, field nodes), or None."""
    return _subfields(info, get_named_type(info.return_type), info.field_nodes).get("nodes")


def _load_selected_text(info, objects: list, node_type, field_nodes, *, required: bool) -> None:
    """Read the selected text of objects, and of what they link to, one query per column.

    The size is checked in SQL first. Text that cannot fit in the response is never read: a
    required load then ends the request; an optional (look-ahead) load is skipped. Look-ahead text
    may never be output, so all of it together is also held to one response's worth per request.
    """
    ctx = _ctx(info)
    for name, (field_type, nodes) in _subfields(info, node_type, field_nodes).items():
        if name in TEXT_FIELDS:
            room = MAX_RESPONSE_BYTES - ctx.response_bytes
            if not required:
                room = min(room, MAX_RESPONSE_BYTES - ctx.read_ahead)
            read = load_text(ctx.session, objects, name, room)
            if read is None:
                if required:
                    raise ResponseTooLarge
            elif not required:
                ctx.read_ahead += read
        elif name in LINKED:
            linked = [getattr(obj, LINKED[name]) for obj in objects]
            _load_selected_text(info, [o for o in linked if o is not None], field_type, nodes, required=required)


def _preload(info, page_items: list, look_ahead: Callable[[], list] | None = None) -> None:
    selection = _node_selection(info)
    if selection is None or not page_items:
        return
    node_type, field_nodes = selection
    if not set(_subfields(info, node_type, field_nodes)) & {*TEXT_FIELDS, *LINKED}:
        return
    key = id(info.field_nodes[0])
    if look_ahead is not None and key not in _ctx(info).preloaded:
        # A nested connection runs once per parent: read every parent's page in one go.
        _ctx(info).preloaded.add(key)
        _load_selected_text(info, look_ahead(), node_type, field_nodes, required=False)
    _load_selected_text(info, page_items, node_type, field_nodes, required=True)


def _issues_connection(info: GraphQLResolveInfo, page) -> dict:
    _ctx(info).loader.prime(issue.id for issue in page.items)
    _preload(info, page.items)
    return _connection(page)


def _page_connection(info: GraphQLResolveInfo, page: Page) -> dict:
    _preload(info, page.items)
    return _connection(page)


def _batched_connection(info, kind: str, issue_id: int, key: Callable, first, after) -> Page:
    loader = _ctx(info).loader
    page = paginate(loader.get(kind, issue_id), key, first, after)

    def every_parents_page() -> list:
        return [item for items in loader.loaded(kind) for item in paginate(items, key, first, after).items]

    _preload(info, page.items, every_parents_page)
    return page


# -- Query ----------------------------------------------------------------------------------


def q_viewer(_root, info):
    ctx = _ctx(info)
    return {"id": ctx.key_uuid, "name": ctx.key_name, "displayName": ctx.key_name, "email": None}


def q_teams(_root, info, first=None, after=None):
    ctx = _ctx(info)
    teams = TeamService(ctx.session).list_teams(team_id=ctx.team_id)
    return _connection(paginate(teams, _by_created, first, after))


def q_team(_root, info, id):  # noqa: A002 - Linear's argument name
    ctx = _ctx(info)
    return _lookup("Team", lambda: TeamService(ctx.session).get_team_ref(id, team_id=ctx.team_id))


def q_projects(_root, info, first=None, after=None, filter=None):  # noqa: A002
    ctx = _ctx(info)
    projects = TeamService(ctx.session).list_projects(ctx.team_id)
    if filter:
        projects = [p for p in projects if _project_matches(p, filter)]
    return _connection(paginate(projects, _by_created, first, after))


def _project_matches(project, spec: Mapping) -> bool:
    if spec.get("id") is not None and not match_id(spec["id"], project_public_id(project)):
        return False
    if spec.get("name") is not None and not match_string(spec["name"], project.name):
        return False
    return True


def q_project(_root, info, id):  # noqa: A002
    ctx = _ctx(info)
    return _lookup("Project", lambda: TeamService(ctx.session).get_project_ref(id, team_id=ctx.team_id))


def q_issues(_root, info, first=None, after=None, filter=None, orderBy=None):  # noqa: A002, N803
    ctx = _ctx(info)
    page = IssueSearchService(ctx.session).search(
        ctx.team_id, issue_filter=filter, order_by=orderBy, first=first, after=after
    )
    return _issues_connection(info, _issue_page(page))


def _issue_page(page) -> Page:
    return Page(page.issues, page.cursors, page.has_next, page.has_previous)


def q_issue(_root, info, id):  # noqa: A002
    ctx = _ctx(info)
    issue = _lookup("Issue", lambda: LinearIssueService(ctx.session).resolve(id, team_id=ctx.team_id))
    ctx.loader.prime([issue.id])
    return issue


def q_initiatives(_root, info, first=None, after=None):
    ctx = _ctx(info)
    initiatives = InitiativeService(ctx.session).list(ctx.team_id)
    return _page_connection(info, paginate(initiatives, _by_created, first, after))


def q_initiative(_root, info, id):  # noqa: A002
    ctx = _ctx(info)
    return _lookup("Initiative", lambda: InitiativeService(ctx.session).get(id, team_id=ctx.team_id))


# -- object fields ----------------------------------------------------------------------------


def _uuid(obj, _info):
    return obj.uuid


def team_states(team, info, first=None, after=None):
    states = TeamService(_ctx(info).session).list_states(_same_team(info, team).id)
    # States keep Linear's workflow order (type, then position): they have no createdAt.
    return _connection(paginate(states, lambda s: (s.position, s.id), first, after, presorted=True))


def team_labels(team, info, first=None, after=None):
    labels = LabelService(_ctx(info).session).list(_same_team(info, team).id)
    return _page_connection(info, paginate(labels, _by_created, first, after))


def team_projects(team, info, first=None, after=None):
    projects = TeamService(_ctx(info).session).list_projects(_same_team(info, team).id)
    return _connection(paginate(projects, _by_created, first, after))


def _same_team(info, team):
    if team.id != _ctx(info).team_id:  # unreachable through scoped lookups; fail closed anyway
        raise not_found("Team")
    return team


def project_url(project, info):
    return f"{_ctx(info).base_url}/projects/{project.id}"


def project_state(project, _info):
    return "started" if project.active else "completed"


def project_teams(project, info, first=None, after=None):
    teams = [project.team] if project.team is not None and project.team_id == _ctx(info).team_id else []
    return _connection(paginate(teams, _by_created, first, after))


def project_issues(project, info, first=None, after=None, filter=None, orderBy=None):  # noqa: A002, N803
    ctx = _ctx(info)
    page = IssueSearchService(ctx.session).search(
        ctx.team_id, issue_filter=filter, order_by=orderBy, first=first, after=after, project_id=project.id
    )
    return _issues_connection(info, _issue_page(page))


def project_milestones(project, info, first=None, after=None):
    ctx = _ctx(info)
    milestones = MilestoneService(ctx.session).list(project.id, team_id=ctx.team_id)
    return _page_connection(info, paginate(milestones, _by_created, first, after))


def issue_url(issue, info):
    return f"{_ctx(info).base_url}/i/{identifier(issue)}"


def issue_priority(issue, _info):
    return stored_to_priority(issue.priority)


def issue_priority_label(issue, _info):
    return PRIORITY_LABELS[stored_to_priority(issue.priority)]


def issue_completed_at(issue, _info):
    return issue.closed_at if issue.state is not None and issue.state.type in COMPLETED_TYPES else None


def issue_canceled_at(issue, _info):
    return issue.closed_at if issue.state is not None and issue.state.type in CANCELED_TYPES else None


def issue_parent(issue, info):
    parent = issue.parent
    if parent is None or parent.team_id != _ctx(info).team_id:
        return None
    _ctx(info).loader.prime([parent.id])
    return parent


def _loaded(kind: str, key: Callable = _by_created):
    def resolve(issue, info, first=None, after=None):
        page = _batched_connection(info, kind, issue.id, key, first, after)
        if kind == "children":
            _ctx(info).loader.prime(i.id for i in page.items)
        return _connection(page)

    return resolve


def issue_comments(issue, info, first=None, after=None, orderBy=None):  # noqa: N803
    key = (lambda c: (as_utc(c.updated_at), c.id)) if orderBy == "updatedAt" else _by_created
    return _connection(_batched_connection(info, "comments", issue.id, key, first, after))


def comment_url_field(comment, info):
    return comment_url(comment, _ctx(info).base_url)


def comment_user(comment, _info):
    if comment.author_kind not in ("user", "api_key"):
        return None
    return {
        "id": _actor_id(comment.author_kind, comment.author_name),
        "name": comment.author_name,
        "displayName": comment.author_name,
        "email": None,
    }


def comment_bot(comment, _info):
    if comment.author_kind != "bot":
        return None
    return {"id": _actor_id("bot", comment.author_name), "name": comment.author_name}


def _actor_id(kind: str, name: str) -> str:
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, f"issue-tracker:actor:{kind}:{name}"))


def comment_issue(comment, info):
    issue = comment.issue
    if issue.team_id != _ctx(info).team_id:
        raise not_found("Issue")
    return issue


def attachment_url_field(attachment, info):
    return attachment_url(attachment, _ctx(info).base_url)


def initiative_url(initiative, info):
    return f"{_ctx(info).base_url}/initiatives/{initiative.uuid}"


def initiative_projects(initiative, info, first=None, after=None):
    projects = [p for p in initiative.projects if p.team_id == _ctx(info).team_id]
    return _connection(paginate(projects, _by_created, first, after))


# -- Mutation ---------------------------------------------------------------------------------


def _issue_ref(info, ref):
    ctx = _ctx(info)
    return _lookup("Issue", lambda: LinearIssueService(ctx.session).resolve(ref, team_id=ctx.team_id))


def _state_id(info, ref):
    ctx = _ctx(info)
    return _lookup("Workflow state", lambda: TeamService(ctx.session).get_state_by_uuid(ref, team_id=ctx.team_id)).id


def _label_ids(info, refs):
    ctx = _ctx(info)
    if refs is not None and len(refs) > MAX_ISSUE_LABELS:  # refused before any lookup
        raise GraphQLError(f"labelIds can name at most {MAX_ISSUE_LABELS} labels", extensions={"code": "INVALID_INPUT"})
    service = LabelService(ctx.session)
    return [_lookup("Label", lambda r=r: service.get_by_uuid(r, team_id=ctx.team_id)).id for r in refs or []]


def _milestone_id(info, ref):
    ctx = _ctx(info)
    return _lookup("Milestone", lambda: MilestoneService(ctx.session).get(ref, team_id=ctx.team_id)).id


def m_issue_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    _lookup("Team", lambda: TeamService(ctx.session).get_team_ref(input["teamId"], team_id=ctx.team_id))
    if not input.get("projectId"):
        raise DomainError("projectId is required: every issue belongs to a project")
    project = _lookup(
        "Project", lambda: TeamService(ctx.session).get_project_ref(input["projectId"], team_id=ctx.team_id)
    )
    state_id = _state_id(info, input["stateId"]) if input.get("stateId") else None
    parent_id = _issue_ref(info, input["parentId"]).id if input.get("parentId") else None
    milestone_id = _milestone_id(info, input["projectMilestoneId"]) if input.get("projectMilestoneId") else None
    # sortOrder is ignored on create and estimate is ignored entirely, as Linear does (ADR 0204 §4).
    issue = LinearIssueService(ctx.session).create(
        project.id,
        input.get("title"),
        description=input.get("description"),
        priority=input.get("priority"),
        state_id=state_id,
        parent_id=parent_id,
        actor=ctx.actor,
        label_ids=_label_ids(info, input.get("labelIds")),
        milestone_id=milestone_id,
        team_id=ctx.team_id,
    )
    ctx.loader.prime([issue.id])
    return {"success": True, "issue": issue}


def m_issue_update(_root, info, id, input):  # noqa: A002
    ctx = _ctx(info)
    issue = _issue_ref(info, id)
    changes: dict[str, object] = {}
    for key, name in (("title", "title"), ("description", "description"), ("priority", "priority")):
        if key in input:
            changes[name] = input[key]
    if "stateId" in input:
        if input["stateId"] is None:
            raise DomainError("stateId cannot be null")
        changes["state_id"] = _state_id(info, input["stateId"])
    if "labelIds" in input:
        changes["label_ids"] = _label_ids(info, input["labelIds"])
    if "parentId" in input:  # an explicit null clears the parent
        changes["parent_id"] = _issue_ref(info, input["parentId"]).id if input["parentId"] else None
    if "projectMilestoneId" in input:
        ref = input["projectMilestoneId"]
        changes["milestone_id"] = _milestone_id(info, ref) if ref else None
    if "sortOrder" in input:
        if input["sortOrder"] is None:
            raise DomainError("sortOrder cannot be null")
        changes["sort_order"] = input["sortOrder"]
    updated = LinearIssueService(ctx.session).update(issue.id, actor=ctx.actor, team_id=ctx.team_id, **changes)
    ctx.loader.prime([updated.id])
    return {"success": True, "issue": updated}


def m_comment_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    issue = _issue_ref(info, input["issueId"])
    comment = CommentService(ctx.session).create(
        issue.id, input.get("body") or "", "api_key", ctx.actor, team_id=ctx.team_id
    )
    return {"success": True, "comment": comment}


def m_issue_label_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    team_id = ctx.team_id
    if input.get("teamId"):
        team_id = _lookup(
            "Team", lambda: TeamService(ctx.session).get_team_ref(input["teamId"], team_id=ctx.team_id)
        ).id
    label = LabelService(ctx.session).create(
        team_id, input["name"], input.get("color") or DEFAULT_LABEL_COLOR, input.get("description")
    )
    return {"success": True, "issueLabel": label}


def m_issue_relation_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    source = _issue_ref(info, input["issueId"])
    target = _issue_ref(info, input["relatedIssueId"])
    relation = RelationService(ctx.session).create(source.id, target.id, input["type"], ctx.actor, team_id=ctx.team_id)
    return {"success": True, "issueRelation": relation}


def m_issue_relation_delete(_root, info, id):  # noqa: A002
    ctx = _ctx(info)
    service = RelationService(ctx.session)
    _lookup("Relation", lambda: service.get(id, team_id=ctx.team_id))
    service.delete(id, ctx.actor, team_id=ctx.team_id)
    return {"success": True}


def m_file_upload(_root, info, contentType, filename, size):  # noqa: N803
    ctx = _ctx(info)
    service = UploadService(ctx.session, ctx.app_secret_key, ctx.upload_dir, ctx.base_url)
    pending = service.create_pending(ctx.team_id, filename, contentType, size)
    return {
        "success": True,
        "uploadFile": {
            "uploadUrl": pending.upload_url,
            "assetUrl": pending.asset_url,
            "contentType": pending.upload.content_type,
            "filename": pending.upload.filename,
            "size": pending.upload.size,
            "headers": pending.headers,
        },
    }


def m_attachment_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    issue = _issue_ref(info, input["issueId"])
    attachment = AttachmentService(ctx.session, ctx.base_url).create(
        issue.id, input["title"], input["url"], ctx.actor, team_id=ctx.team_id
    )
    return {"success": True, "attachment": attachment}


def m_initiative_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    initiative = InitiativeService(ctx.session).create(
        ctx.team_id,
        input["name"],
        description=input.get("description"),
        content=input.get("content"),
        status=input.get("status") or "Planned",
        target_date=input.get("targetDate"),
    )
    return {"success": True, "initiative": initiative}


def m_initiative_update(_root, info, id, input):  # noqa: A002
    ctx = _ctx(info)
    _lookup("Initiative", lambda: InitiativeService(ctx.session).get(id, team_id=ctx.team_id))
    changes = {}
    for key, name in (
        ("name", "name"),
        ("description", "description"),
        ("content", "content"),
        ("status", "status"),
        ("targetDate", "target_date"),
    ):
        if key in input:
            changes[name] = input[key]
    initiative = InitiativeService(ctx.session).update(id, team_id=ctx.team_id, **changes)
    return {"success": True, "initiative": initiative}


def m_initiative_to_project_create(_root, info, input):  # noqa: A002
    ctx = _ctx(info)
    service = InitiativeService(ctx.session)
    _lookup("Initiative", lambda: service.get(input["initiativeId"], team_id=ctx.team_id))
    project = _lookup(
        "Project", lambda: TeamService(ctx.session).get_project_ref(input["projectId"], team_id=ctx.team_id)
    )
    service.link_project(input["initiativeId"], project.id, team_id=ctx.team_id)  # linking twice is a no-op
    return {"success": True}


RESOLVERS: dict[str, dict[str, Resolver]] = {
    "Query": {
        "viewer": q_viewer,
        "teams": q_teams,
        "team": q_team,
        "projects": q_projects,
        "project": q_project,
        "issues": q_issues,
        "issue": q_issue,
        "initiatives": q_initiatives,
        "initiative": q_initiative,
    },
    "Mutation": {
        "issueCreate": m_issue_create,
        "issueUpdate": m_issue_update,
        "commentCreate": m_comment_create,
        "issueLabelCreate": m_issue_label_create,
        "issueRelationCreate": m_issue_relation_create,
        "issueRelationDelete": m_issue_relation_delete,
        "fileUpload": m_file_upload,
        "attachmentCreate": m_attachment_create,
        "initiativeCreate": m_initiative_create,
        "initiativeUpdate": m_initiative_update,
        "initiativeToProjectCreate": m_initiative_to_project_create,
    },
    "Team": {
        "id": _uuid,
        "issueEstimationType": lambda _team, _info: "notUsed",
        "states": team_states,
        "labels": team_labels,
        "projects": team_projects,
    },
    "WorkflowState": {"id": _uuid},
    "IssueLabel": {"id": _uuid},
    "Project": {
        "id": lambda project, _info: project_public_id(project),
        "description": lambda _project, _info: "",
        "state": project_state,
        "url": project_url,
        "teams": project_teams,
        "issues": project_issues,
        "projectMilestones": project_milestones,
    },
    "ProjectMilestone": {"id": _uuid, "targetDate": lambda m, _info: m.target_date},
    "Issue": {
        "id": _uuid,
        "identifier": lambda issue, _info: identifier(issue),
        "url": issue_url,
        "priority": issue_priority,
        "priorityLabel": issue_priority_label,
        "sortOrder": lambda issue, _info: issue.sort_order,
        "createdAt": lambda issue, _info: issue.created_at,
        "updatedAt": lambda issue, _info: issue.updated_at,
        "completedAt": issue_completed_at,
        "canceledAt": issue_canceled_at,
        "projectMilestone": lambda issue, _info: issue.milestone,
        "parent": issue_parent,
        "children": _loaded("children"),
        "labels": _loaded("labels"),
        "comments": issue_comments,
        "relations": _loaded("relations"),
        "inverseRelations": _loaded("inverseRelations"),
        "attachments": _loaded("attachments"),
    },
    "Comment": {
        "id": _uuid,
        "createdAt": lambda comment, _info: comment.created_at,
        "updatedAt": lambda comment, _info: comment.updated_at,
        "url": comment_url_field,
        "user": comment_user,
        "botActor": comment_bot,
        "issue": comment_issue,
    },
    "IssueRelation": {"id": _uuid, "issue": lambda r, _info: r.issue, "relatedIssue": lambda r, _info: r.related_issue},
    "Attachment": {"id": _uuid, "url": attachment_url_field},
    "Initiative": {
        "id": _uuid,
        "targetDate": lambda initiative, _info: initiative.target_date,
        "url": initiative_url,
        "projects": initiative_projects,
    },
}
