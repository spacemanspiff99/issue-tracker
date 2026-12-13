"""Team labels, markdown descriptions and sub-issues (ADR 0204, issue 0191)."""

from __future__ import annotations

import pytest

from issue_tracker.domain.models import IssueEvent
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError, IssueService, ProjectService


@pytest.fixture
def wea(session):
    teams = TeamService(session)
    team = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    other = teams.create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
    project = teams.create_project(team.id, "weather-app")
    other_project = teams.create_project(other.id, "other")
    return team, other, project, other_project


def test_label_create_list_and_case_insensitive_uniqueness(session, wea):
    team, other, _, _ = wea
    labels = LabelService(session)
    bug = labels.create(team.id, "Bug", "#eb5757", "Something is broken")
    labels.create(team.id, "feature", "#5e6ad2")

    assert [label.name for label in labels.list(team.id)] == ["Bug", "feature"]
    assert labels.get(team.id, "BUG").id == bug.id
    assert labels.get(team.id, bug.uuid).id == bug.id
    assert len(bug.uuid) == 36 and bug.description == "Something is broken"
    with pytest.raises(DomainError):
        labels.create(team.id, "bug")
    assert labels.create(other.id, "Bug").team_id == other.id


@pytest.mark.parametrize("name,color", [("", "#ffffff"), ("x" * 81, "#ffffff"), ("ok", "red"), ("ok", "#fff")])
def test_label_validation(session, wea, name, color):
    with pytest.raises(DomainError):
        LabelService(session).create(wea[0].id, name, color)


def test_set_add_remove_issue_labels_and_events(session, wea):
    team, _, project, _ = wea
    labels = LabelService(session)
    bug, feature, docs = (labels.create(team.id, n) for n in ("Bug", "Feature", "Docs"))
    issue = LinearIssueService(session).create(project.id, "Labelled")

    labels.set_issue_labels(issue.id, [bug.id, feature.id, bug.id], actor="api-key:relay")
    assert [label.name for label in labels.issue_labels(issue)] == ["Bug", "Feature"]
    labels.add_issue_labels(issue.id, [docs.id, bug.id])
    assert [label.name for label in labels.issue_labels(issue)] == ["Bug", "Docs", "Feature"]
    labels.remove_issue_labels(issue.id, [feature.id])
    labels.set_issue_labels(issue.id, [docs.id, bug.id])  # same set: no event
    labels.set_issue_labels(issue.id, [])
    assert labels.issue_labels(issue) == []

    events = session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="labels").order_by(IssueEvent.id)
    assert [e.message for e in events] == [
        "Labels changed from [] to [Bug, Feature]",
        "Labels changed from [Bug, Feature] to [Bug, Docs, Feature]",
        "Labels changed from [Bug, Docs, Feature] to [Bug, Docs]",
        "Labels changed from [Bug, Docs] to []",
    ]


def test_labels_are_team_scoped_and_legacy_issues_refused(session, wea):
    team, other, project, _ = wea
    foreign = LabelService(session).create(other.id, "Foreign")
    issue = LinearIssueService(session).create(project.id, "x")
    legacy = IssueService(session).create_issue(ProjectService(session).create_project("Tracker").id, "L", "- [ ] ac")
    mine = LabelService(session).create(team.id, "Mine")

    with pytest.raises(DomainError):
        LabelService(session).set_issue_labels(issue.id, [foreign.id])
    with pytest.raises(DomainError):
        LabelService(session).set_issue_labels(issue.id, [999999])
    with pytest.raises(DomainError):
        LabelService(session).set_issue_labels(legacy.id, [mine.id])
    assert legacy.label_links == []


def test_markdown_description_round_trips_verbatim(session, wea):
    body = "## Goal\n\n- [ ] first\n- [x] second\n\n```python\nprint('hi')\n```\n"
    issue = LinearIssueService(session).create(wea[2].id, "Markdown", description=body)
    session.expire_all()
    assert LinearIssueService(session).get(issue.id).description == body
    LinearIssueService(session).update(issue.id, description="")
    assert LinearIssueService(session).get(issue.id).description is None


def test_sub_issues_list_in_number_order(session, wea):
    service = LinearIssueService(session)
    parent = service.create(wea[2].id, "Epic")
    first = service.create(wea[2].id, "Child A", parent_id=parent.id)
    second = service.create(wea[2].id, "Child B", parent_id=parent.id)
    service.create(wea[2].id, "Unrelated")
    session.expire_all()

    parent = service.get(parent.id)
    assert [child.id for child in parent.children] == [first.id, second.id]
    service.update(first.id, parent_id=None)
    session.expire_all()
    assert [child.id for child in service.get(parent.id).children] == [second.id]


def test_label_changes_bump_issue_updated_at(session, wea):
    team, _, project, _ = wea
    labels = LabelService(session)
    bug = labels.create(team.id, "Bug")
    issue = LinearIssueService(session).create(project.id, "Bump me")
    session.refresh(issue)
    stamp = issue.updated_at

    labels.set_issue_labels(issue.id, [bug.id])
    session.refresh(issue)
    assert issue.updated_at > stamp
    after_set = issue.updated_at
    labels.set_issue_labels(issue.id, [bug.id])  # unchanged set: no bump
    session.refresh(issue)
    assert issue.updated_at == after_set
