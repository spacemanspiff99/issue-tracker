"""WEA workspace setup (issue 0188 AC1, ADR 0204 §2)."""

from __future__ import annotations

from sqlalchemy import func, select

from issue_tracker.domain.models import Issue, Label, Project, Team, WorkflowState
from issue_tracker.services.label_admin import update_label
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.owner_setup import SEED_LABELS, setup_linear_workspace
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import DomainError, ProjectService

ADR_STATES = [
    ("Pending", "backlog"),
    ("Planned", "unstarted"),
    ("In Progress", "started"),
    ("In Review", "started"),
    ("Merged", "started"),
    ("UAT", "started"),
    ("Done", "completed"),
    ("Canceled", "canceled"),
    ("Duplicate", "duplicate"),
]


def _counts(session):
    return tuple(session.scalar(select(func.count()).select_from(m)) for m in (Team, WorkflowState, Project, Label))


def test_setup_creates_the_adr_team_states_and_projects(session):
    result = setup_linear_workspace(session)

    team = TeamService(session).get_team_by_key("WEA")
    states = sorted(TeamService(session).list_states(team.id), key=lambda s: s.position)
    assert [(s.name, s.type) for s in states] == ADR_STATES
    assert team.default_state.name == "Pending"
    assert team.next_number == 9001
    projects = TeamService(session).list_projects(team.id)
    assert sorted(p.name for p in projects) == ["matterhub", "relay67", "weather-app"]
    assert session.scalar(select(func.count(Issue.id))) == 0
    assert [label.name for label in LabelService(session).list(team.id)] == sorted(SEED_LABELS, key=str.lower)
    assert result.created_team and result.conflicts == []


def test_running_setup_again_changes_nothing_and_keeps_next_number(session):
    setup_linear_workspace(session)
    team = TeamService(session).get_team_by_key("WEA")
    project = TeamService(session).list_projects(team.id)[0]
    issue = LinearIssueService(session).create(project.id, "first")
    assert issue.number == 9001
    label = LabelService(session).get(team.id, "owner-action")
    update_label(session, team.id, label.uuid, name="needs-owner", color="#112233", description="")
    before = _counts(session)

    result = setup_linear_workspace(session)

    session.expire_all()
    assert _counts(session) == before  # a renamed label is not seeded again
    assert TeamService(session).get_team_by_key("WEA").next_number == 9002
    assert not result.created_team and result.created_projects == []


def test_a_legacy_project_with_a_setup_name_is_reported_and_left_alone(session):
    legacy = ProjectService(session).create_project(name="weather-app")

    result = setup_linear_workspace(session)

    session.expire_all()
    assert session.get(Project, legacy.id).team_id is None
    assert result.conflicts == ["weather-app"]
    assert sorted(result.created_projects) == ["matterhub", "relay67"]


def test_update_label_validates_and_stays_inside_the_team(session):
    setup_linear_workspace(session)
    team = TeamService(session).get_team_by_key("WEA")
    service = LabelService(session)
    one = service.create(team.id, "one")
    service.create(team.id, "two")

    for bad in ({"name": "TWO"}, {"name": " "}, {"color": "red"}, {"name": "x\x00"}, {"name": "x" * 81}):
        values = {"name": "one", "color": "#95a2b3", "description": None} | bad
        try:
            update_label(session, team.id, one.uuid, **values)
        except DomainError:
            continue
        raise AssertionError(f"accepted {bad}")
    try:
        update_label(session, team.id + 1, one.uuid, name="x", color="#95a2b3", description=None)
    except DomainError:
        pass
    else:
        raise AssertionError("another team's label was edited")
    renamed = update_label(session, team.id, one.uuid, name="One", color="#000000", description="d")
    assert (renamed.name, renamed.color, renamed.description) == ("One", "#000000", "d")
