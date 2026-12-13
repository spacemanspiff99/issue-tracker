"""Project milestones and minimal initiatives (ADR 0204, issue 0194)."""

from __future__ import annotations

from datetime import date

import pytest

from issue_tracker.domain.models import IssueEvent
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError, ProjectService


@pytest.fixture
def world(session):
    teams = TeamService(session)
    wea = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    oth = teams.create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
    app = teams.create_project(wea.id, "weather-app")
    relay = teams.create_project(wea.id, "Relay67")
    other = teams.create_project(oth.id, "other")
    return wea, oth, app, relay, other


def test_milestone_create_list_order_and_case_sensitive_names(session, world):
    _, _, app, relay, _ = world
    ms = MilestoneService(session)
    beta = ms.create(app.id, "Beta", "first cut", date(2027, 1, 15))
    ga = ms.create(app.id, "GA")
    lower = ms.create(app.id, "beta")  # case-sensitive: a different name

    assert [m.name for m in ms.list(app.id)] == ["Beta", "GA", "beta"]
    assert beta.target_date == date(2027, 1, 15) and len(ga.uuid) == 36 and lower.id != beta.id
    assert ms.get_by_name(app.id, "GA").id == ga.id
    with pytest.raises(DomainError):
        ms.create(app.id, "Beta")
    assert ms.create(relay.id, "Beta").project_id == relay.id


def test_milestone_validation_and_legacy_projects(session, world):
    ms = MilestoneService(session)
    with pytest.raises(DomainError):
        ms.create(world[2].id, "  ")
    with pytest.raises(DomainError):
        ms.create(ProjectService(session).create_project("Tracker").id, "M1")


def test_milestone_rename_rejects_clash(session, world):
    ms = MilestoneService(session)
    a = ms.create(world[2].id, "A")
    ms.create(world[2].id, "B")
    with pytest.raises(DomainError):
        ms.update(a.uuid, name="B")
    assert ms.update(a.uuid, name="A2", target_date=date(2027, 2, 1)).name == "A2"


def test_assign_issue_filter_by_name_and_events(session, world):
    _, _, app, relay, _ = world
    ms = MilestoneService(session)
    issues = LinearIssueService(session)
    beta = ms.create(app.id, "Beta")
    other = ms.create(relay.id, "Beta")
    first, second, _ = (issues.create(app.id, t) for t in ("one", "two", "three"))

    ms.assign(first.id, beta.uuid, actor="mcp")
    ms.assign(second.id, beta.uuid)
    assert [i.id for i in ms.issues_in(app.id, "Beta")] == [first.id, second.id]
    assert ms.issues_in(app.id, "beta") == []
    with pytest.raises(DomainError):
        ms.assign(first.id, other.uuid)

    ms.assign(second.id, None)
    assert [i.id for i in ms.issues_in(app.id, "Beta")] == [first.id]
    events = session.query(IssueEvent).filter_by(issue_id=second.id, event_type="milestone").order_by(IssueEvent.id)
    assert [e.message for e in events] == ["Milestone changed from - to Beta", "Milestone changed from Beta to -"]


def test_initiative_create_update_and_validation(session, world):
    wea = world[0]
    service = InitiativeService(session)
    item = service.create(wea.id, "Q1 launch", "short", "## Plan", "Active", date(2027, 3, 31))
    assert (item.status, item.content, len(item.uuid)) == ("Active", "## Plan", 36)
    assert [i.name for i in service.list(wea.id)] == ["Q1 launch"]

    assert service.update(item.uuid, status="Completed").status == "Completed"
    assert item.content == "## Plan"
    with pytest.raises(DomainError):
        service.update(item.uuid, status="Done")
    with pytest.raises(DomainError):
        service.create(wea.id, "x", description="d" * 256)
    with pytest.raises(DomainError):
        service.create(wea.id, "")


def test_initiative_project_links_are_team_scoped_and_idempotent(session, world):
    wea, _, app, relay, other = world
    service = InitiativeService(session)
    item = service.create(wea.id, "Launch")

    service.link_project(item.uuid, relay.id)
    service.link_project(item.uuid, app.id)
    service.link_project(item.uuid, app.id)
    assert [p.name for p in item.projects] == ["Relay67", "weather-app"]
    with pytest.raises(DomainError):
        service.link_project(item.uuid, other.id)


NUL = "abc\x00def"


def test_milestone_actor_is_capped_to_the_event_column(session, world):
    app = world[2]
    ms = MilestoneService(session)
    beta = ms.create(app.id, "Beta")
    issue = LinearIssueService(session).create(app.id, "one")

    ms.assign(issue.id, beta.uuid, actor="a" * 300)  # IssueEvent.actor is VARCHAR(120) on PostgreSQL
    event = session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="milestone").one()
    assert event.actor == "a" * 120


@pytest.mark.parametrize(
    "call",
    [
        lambda s, w: MilestoneService(s).get(NUL),
        lambda s, w: MilestoneService(s).update(NUL, name="x"),
        lambda s, w: MilestoneService(s).assign(LinearIssueService(s).create(w[2].id, "one").id, NUL),
        lambda s, w: MilestoneService(s).get_by_name(w[2].id, NUL),
        lambda s, w: MilestoneService(s).create(w[2].id, NUL),
        lambda s, w: MilestoneService(s).create(w[2].id, "ok", description=NUL),
        lambda s, w: InitiativeService(s).get(NUL),
        lambda s, w: InitiativeService(s).update(NUL, status="Active"),
        lambda s, w: InitiativeService(s).link_project(NUL, w[2].id),
        lambda s, w: InitiativeService(s).create(w[0].id, NUL),
        lambda s, w: InitiativeService(s).create(w[0].id, "ok", description=NUL),
        lambda s, w: InitiativeService(s).create(w[0].id, "ok", content=NUL),
    ],
)
def test_nul_bytes_and_garbage_are_domain_errors_not_driver_errors(session, world, call):
    with pytest.raises(DomainError):
        call(session, world)


def test_uuid_lookups_accept_canonical_variants_and_name_filter_ignores_nul(session, world):
    wea, _, app, _, _ = world
    ms = MilestoneService(session)
    beta = ms.create(app.id, "Beta")
    item = InitiativeService(session).create(wea.id, "Launch")

    assert ms.get(f"  {beta.uuid.upper()} ").id == beta.id
    assert InitiativeService(session).get(item.uuid.upper()).id == item.id
    assert ms.issues_in(app.id, NUL) == []
    with pytest.raises(DomainError):
        ms.get("x" * 500)
