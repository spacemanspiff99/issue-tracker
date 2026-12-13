"""Teams, workflow states and Linear-mode issues (ADR 0204, issue 0190)."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import IntegrityError

from issue_tracker.domain.enums import IssueStatus
from issue_tracker.domain.linear import parse_identifier, priority_to_stored, stored_to_priority
from issue_tracker.domain.models import Issue, IssueEvent
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.teams import WEA_STATES, TeamService, identifier
from issue_tracker.services.tracker import (
    DomainError,
    IssueService,
    ProjectService,
    SprintService,
    compact_issue,
)


def _wea(session, next_number: int = 9001):
    return TeamService(session).create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=next_number)


def test_team_seeds_states_in_type_order_with_default(session):
    team = _wea(session)
    states = TeamService(session).list_states(team.id)

    assert [s.name for s in states][:3] == ["Pending", "Planned", "In Progress"]
    assert team.default_state.name == "Pending"
    assert TeamService(session).get_state(team.id, "in review").name == "In Review"


@pytest.mark.parametrize("key", ["", "wea-1", "1WEA", "W" * 21])
def test_team_key_is_validated(session, key):
    with pytest.raises(DomainError):
        TeamService(session).create_team(key, "x", WEA_STATES, "Pending")


def test_duplicate_team_and_state_names_are_refused(session):
    team = _wea(session)
    with pytest.raises(DomainError):
        _wea(session)
    with pytest.raises(DomainError):
        TeamService(session).add_state(team.id, "pending", "backlog")


def test_linear_issue_numbers_are_team_wide_and_sequence_stays_shared_with_sprints(session):
    team = _wea(session)
    weather = TeamService(session).create_project(team.id, "weather-app")
    relay = TeamService(session).create_project(team.id, "Relay67")
    service = LinearIssueService(session)

    first = service.create(weather.id, "First")
    sprint = SprintService(session).create_sprint(weather.id, "Sprint in a Linear project")
    second = service.create(relay.id, "Second")
    third = service.create(weather.id, "Third")

    assert [identifier(i) for i in (first, second, third)] == ["WEA-9001", "WEA-9002", "WEA-9003"]
    assert (first.sequence, sprint.sequence, third.sequence) == (1, 2, 3)
    assert second.sequence == 1
    assert compact_issue(first)["sequence"] == "WEA-9001"


def test_linear_issue_defaults(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    issue = LinearIssueService(session).create(project.id, "Defaults", description="## Body", priority=3)

    assert issue.state.name == "Pending"
    assert issue.status == IssueStatus.BACKLOG
    assert issue.priority == "normal"
    assert issue.acceptance_criteria == ""
    assert issue.description == "## Body"
    assert len(issue.uuid) == 36
    assert issue.closed_at is None


def test_state_transitions_derive_status_close_and_reopen(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    service = LinearIssueService(session)
    issue = service.create(project.id, "Moves")
    states = {s.name: s for s in TeamService(session).list_states(team.id)}

    service.update(issue.id, state_id=states["In Review"].id, actor="api-key:relay")
    assert issue.status == IssueStatus.IN_PROGRESS

    service.update(issue.id, state_id=states["Done"].id, actor="api-key:relay")
    assert issue.status == IssueStatus.DONE
    assert issue.closed_at is not None
    assert issue.closed_by == "api-key:relay"

    service.update(issue.id, state_id=states["Planned"].id, actor="mcp")
    assert issue.status == IssueStatus.BACKLOG
    assert issue.closed_at is None and issue.closed_by is None

    events = session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="state").order_by(IssueEvent.id)
    messages = [e.message for e in events]
    assert messages == [
        "State changed from Pending to In Review",
        "State changed from In Review to Done",
        "State changed from Done to Planned",
    ]


def test_duplicate_state_requires_a_relation(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    service = LinearIssueService(session)
    issue = service.create(project.id, "Dup")
    duplicate = TeamService(session).get_state(team.id, "Duplicate")

    with pytest.raises(DomainError):
        service.update(issue.id, state_id=duplicate.id)


def test_state_from_another_team_is_refused(session):
    wea = _wea(session)
    other = TeamService(session).create_team("OTH", "Other", [("Todo", "unstarted", "#000")], "Todo")
    project = TeamService(session).create_project(wea.id, "weather-app")
    foreign = TeamService(session).get_state(other.id, "Todo")

    with pytest.raises(DomainError):
        LinearIssueService(session).create(project.id, "x", state_id=foreign.id)


def test_parent_rules(session):
    wea = _wea(session)
    other = TeamService(session).create_team("OTH", "Other", [("Todo", "unstarted", "#000")], "Todo")
    project = TeamService(session).create_project(wea.id, "weather-app")
    other_project = TeamService(session).create_project(other.id, "other")
    service = LinearIssueService(session)
    parent = service.create(project.id, "Parent")
    child = service.create(project.id, "Child", parent_id=parent.id)
    stranger = service.create(other_project.id, "Stranger")

    assert child.parent.id == parent.id
    with pytest.raises(DomainError):
        service.update(parent.id, parent_id=child.id)
    with pytest.raises(DomainError):
        service.update(child.id, parent_id=stranger.id)
    service.update(child.id, parent_id=None)
    assert child.parent_id is None


def test_get_by_identifier(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    issue = LinearIssueService(session).create(project.id, "Find me")

    assert LinearIssueService(session).get_by_identifier("wea-9001").id == issue.id
    with pytest.raises(DomainError):
        LinearIssueService(session).get_by_identifier("WEA-1")
    with pytest.raises(DomainError):
        LinearIssueService(session).get_by_identifier("not an id")


def test_legacy_operations_refuse_linear_issues_and_projects(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    linear = LinearIssueService(session).create(project.id, "Linear")
    legacy_project = ProjectService(session).create_project("Tracker")
    legacy = IssueService(session).create_issue(legacy_project.id, "Legacy", "- [ ] ac")
    issues = IssueService(session)

    with pytest.raises(DomainError):
        issues.create_issue(project.id, "Wrong door", "- [ ] ac")
    with pytest.raises(DomainError):
        issues.update_status(linear.id, "done", originating_llm="x", closed_by="y")
    with pytest.raises(DomainError):
        issues.update_workflow_state(linear.id, "verifying")
    with pytest.raises(DomainError):
        issues.update_issue(linear.id, title="nope")
    with pytest.raises(DomainError):
        issues.add_dependency(linear.id, legacy.id)
    with pytest.raises(DomainError):
        LinearIssueService(session).update(legacy.id, title="nope")


def test_legacy_issues_are_unchanged_and_cross_project_search_excludes_linear(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    LinearIssueService(session).create(project.id, "Linear")
    legacy_project = ProjectService(session).create_project("Tracker")
    legacy = IssueService(session).create_issue(legacy_project.id, "Legacy", "- [ ] ac")

    assert (legacy.team_id, legacy.number, legacy.state_id) == (None, None, None)
    assert len(legacy.uuid) == 36 and legacy.updated_at is not None
    assert compact_issue(legacy)["sequence"] == "0001"
    assert [i.title for i in IssueService(session).search()] == ["Legacy"]
    assert IssueService(session).search(project_id=project.id) == []


def test_linear_fields_check_constraint(session):
    legacy_project = ProjectService(session).create_project("Tracker")
    team = _wea(session)
    session.add(
        Issue(
            project_id=legacy_project.id,
            sequence=99,
            slug="0099-bad",
            title="Bad",
            acceptance_criteria="",
            labels={},
            team_id=team.id,
        )
    )
    with pytest.raises(IntegrityError):
        session.commit()
    session.rollback()


def test_priority_and_identifier_mappings():
    assert [priority_to_stored(i) for i in range(5)] == ["none", "urgent", "high", "normal", "low"]
    assert stored_to_priority("medium") == stored_to_priority("normal") == 3
    assert stored_to_priority(None) == 0
    with pytest.raises(ValueError):
        priority_to_stored(7)
    assert parse_identifier(" wea-12 ") == ("WEA", 12)
    assert parse_identifier("0185") is None


def test_create_in_duplicate_state_is_refused(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    duplicate = TeamService(session).get_state(team.id, "Duplicate")
    with pytest.raises(DomainError):
        LinearIssueService(session).create(project.id, "Born duplicate", state_id=duplicate.id)
    assert team.next_number == 9001


def test_legacy_views_reorder_and_next_action_ignore_linear_issues(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    linear = LinearIssueService(session).create(project.id, "Linear")
    issues = IssueService(session)

    issues.reorder_backlog(project.id, [linear.id])
    assert linear.labels == {}
    next_action = SprintService(session).next_action(project.id)
    assert next_action["next_issue"] is None and next_action["in_progress_count"] == 0
    assert issues.list_project_view(project.id) == []


def test_bad_priority_is_a_domain_error_and_noop_update_logs_nothing(session):
    team = _wea(session)
    project = TeamService(session).create_project(team.id, "weather-app")
    service = LinearIssueService(session)
    issue = service.create(project.id, "P")
    with pytest.raises(DomainError):
        service.update(issue.id, priority="x")
    with pytest.raises(DomainError):
        service.create(project.id, "Q", priority=9)

    service.update(issue.id, title="P")
    assert session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="updated").count() == 0
    stamp = issue.updated_at
    service.update(issue.id, title="P2")
    session.refresh(issue)
    assert issue.updated_at >= stamp
    assert session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="updated").count() == 1


def test_concurrent_creates_get_distinct_numbers_on_postgres(engine):
    import threading

    from sqlalchemy.orm import sessionmaker

    if engine.dialect.name != "postgresql":
        pytest.skip("row locks need PostgreSQL")
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with maker() as setup:
        team = _wea(setup)
        project_id = TeamService(setup).create_project(team.id, "weather-app").id
        team_id = team.id

    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker(n: int) -> None:
        with maker() as s:
            from issue_tracker.domain.models import Project, Team

            s.get(Team, team_id)  # preload, as the service does, to expose stale reads
            s.get(Project, project_id)
            barrier.wait()
            try:
                results.append(identifier(LinearIssueService(s).create(project_id, f"race {n}")))
            except Exception as exc:  # noqa: BLE001 - the assertion reports it
                results.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(map(str, results)) == ["WEA-9001", "WEA-9002"]
