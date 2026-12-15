"""Service-layer changes for /graphql (issue 0197; IT-1, IT-3, IT-5).

Team scope on LinearIssueService, LabelService and TeamService lookups; inputs that PostgreSQL
would reject (over-long titles, NUL, out-of-range ids, non-numeric sort orders, garbage dates)
become DomainErrors before they reach the driver; labels and milestone are written atomically.
"""

from __future__ import annotations

from datetime import date

import pytest

from issue_tracker.domain.models import Issue, IssueEvent, IssueLabelLink
from issue_tracker.services.comments import CommentService
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import WEA_STATES, TeamService, project_public_id
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.uploads import AttachmentService


@pytest.fixture
def world(session):
    teams = TeamService(session)
    a = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    b = teams.create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
    pa, pb = teams.create_project(a.id, "weather-app"), teams.create_project(b.id, "other")
    issues = LinearIssueService(session)
    a1, b1 = issues.create(pa.id, "A1"), issues.create(pb.id, "B1")
    la, lb = LabelService(session).create(a.id, "a-label"), LabelService(session).create(b.id, "b-label")
    return a, b, pa, pb, a1, b1, la, lb


def _not_found(call):
    with pytest.raises(DomainError, match="not found"):
        call()


def test_linear_issue_lookups_are_team_scoped(session, world):
    a, b, pa, pb, a1, b1, la, lb = world
    svc = LinearIssueService(session)
    _not_found(lambda: svc.get(b1.id, team_id=a.id))
    _not_found(lambda: svc.get_by_identifier("OTH-1", team_id=a.id))
    _not_found(lambda: svc.get_by_uuid(b1.uuid, team_id=a.id))
    _not_found(lambda: svc.resolve(b1.uuid, team_id=a.id))
    _not_found(lambda: svc.resolve("OTH-1", team_id=a.id))
    assert svc.resolve("wea-9001", team_id=a.id).id == a1.id
    assert svc.resolve(a1.uuid.upper(), team_id=a.id).id == a1.id
    assert svc.get_by_identifier("OTH-1").id == b1.id  # unscoped callers (web, stdio MCP) see every team


def test_linear_issue_writes_are_team_scoped(session, world):
    a, b, pa, pb, a1, b1, la, lb = world
    svc = LinearIssueService(session)
    _not_found(lambda: svc.create(pb.id, "intrusion", team_id=a.id))
    _not_found(lambda: svc.update(b1.id, title="hijacked", team_id=a.id))
    _not_found(lambda: svc.create(pa.id, "x", label_ids=[lb.id], team_id=a.id))
    _not_found(lambda: svc.create(pa.id, "x", parent_id=b1.id, team_id=a.id))
    _not_found(lambda: svc.update(a1.id, label_ids=[lb.id], team_id=a.id))
    _not_found(lambda: svc.update(a1.id, parent_id=b1.id, team_id=a.id))
    with pytest.raises(DomainError):
        svc.update(a1.id, state_id=b.default_state_id, team_id=a.id)
    session.refresh(b1)
    assert b1.title == "B1" and session.query(Issue).count() == 2


def test_label_service_issue_methods_take_team_scope(session, world):
    a, b, pa, pb, a1, b1, la, lb = world
    labels = LabelService(session)
    for method in (labels.set_issue_labels, labels.add_issue_labels, labels.remove_issue_labels):
        _not_found(lambda m=method: m(b1.id, [lb.id], "api-key:a", team_id=a.id))
    _not_found(lambda: labels.get_by_uuid(lb.uuid, team_id=a.id))
    assert labels.get_by_uuid(la.uuid, team_id=a.id).id == la.id
    labels.set_issue_labels(b1.id, [lb.id])
    labels.set_issue_labels(a1.id, [la.id], team_id=a.id)
    loaded = labels.labels_for_issues([a1.id, b1.id], team_id=a.id)
    assert [x.name for x in loaded[a1.id]] == ["a-label"] and loaded[b1.id] == []


def test_batch_loaders_never_cross_teams(session, world):
    a, b, pa, pb, a1, b1, la, lb = world
    CommentService(session).create(b1.id, "secret", "user", "b")
    b2 = LinearIssueService(session).create(pb.id, "B2", parent_id=b1.id)
    RelationService(session).create(b1.id, b2.id, "blocks")
    AttachmentService(session, "http://x").create(b1.id, "t", "https://example.com/x")
    ids = [a1.id, b1.id]
    assert CommentService(session).for_issues(ids, team_id=a.id)[b1.id] == []
    assert LinearIssueService(session).children_for(ids, team_id=a.id)[b1.id] == []
    assert RelationService(session).for_issues(ids, team_id=a.id)[b1.id] == []
    assert RelationService(session).for_issues([b2.id], team_id=a.id, inverse=True)[b2.id] == []
    assert AttachmentService(session, "http://x").for_issues(ids, team_id=a.id)[b1.id] == []
    assert AttachmentService(session, "http://x").list(b1.id, team_id=a.id) == []
    assert len(CommentService(session).for_issues(ids, team_id=b.id)[b1.id]) == 1


def test_team_lookups_by_key_uuid_and_scope(session, world):
    a, b, *_ = world
    teams = TeamService(session)
    assert teams.get_team_ref("wea").id == a.id and teams.get_team_ref(a.uuid).id == a.id
    _not_found(lambda: teams.get_team_ref("OTH", team_id=a.id))
    _not_found(lambda: teams.get_team_ref(b.uuid, team_id=a.id))
    _not_found(lambda: teams.get_team(b.id, scope=a.id))
    assert [t.key for t in teams.list_teams(team_id=a.id)] == ["WEA"]
    for garbage in ("WEA\x00", "\x00", "K" * 5000, "", "   "):
        _not_found(lambda g=garbage: teams.get_team_by_key(g))
    _not_found(lambda: teams.get_state_by_uuid(b.default_state.uuid, team_id=a.id))


def test_project_lookup_by_public_id_or_name_within_the_team(session, world):
    a, b, pa, pb, *_ = world
    teams = TeamService(session)
    assert teams.get_project_ref(project_public_id(pa), team_id=a.id).id == pa.id
    assert teams.get_project_ref("weather-app", team_id=a.id).id == pa.id
    assert teams.get_project_ref("WEATHER-APP", team_id=a.id).id == pa.id  # unique case-insensitive match
    assert project_public_id(pa) == project_public_id(pa) != project_public_id(pb)
    for ref in ("other", project_public_id(pb), "x\x00", "p" * 5000, ""):
        _not_found(lambda r=ref: teams.get_project_ref(r, team_id=a.id))


@pytest.mark.parametrize("title", ["x" * 241, "", "   ", "a\x00b", None])
def test_issue_title_must_fit_the_column(session, world, title):
    _, _, pa, _, a1, *_ = world
    svc = LinearIssueService(session)
    with pytest.raises(DomainError):
        svc.create(pa.id, title)
    with pytest.raises(DomainError):
        svc.update(a1.id, title=title)
    assert svc.create(pa.id, "y" * 240).title == "y" * 240


@pytest.mark.parametrize("value", ["abc", float("nan"), float("inf"), None, True, "1e999"])
def test_sort_order_must_be_a_finite_number(session, world, value):
    a1 = world[4]
    with pytest.raises(DomainError):
        LinearIssueService(session).update(a1.id, sort_order=value)
    assert LinearIssueService(session).update(a1.id, sort_order="2.5").sort_order == 2.5


@pytest.mark.parametrize("value", [2**31, 2**63, 0, -1])
def test_out_of_range_row_ids_are_not_found(session, world, value):
    a, b, pa, *_ = world
    _not_found(lambda: LinearIssueService(session).get(value))
    _not_found(lambda: LinearIssueService(session).create(value, "x"))
    _not_found(lambda: LabelService(session).set_issue_labels(value, []))
    _not_found(lambda: CommentService(session).create(value, "b", "user", "u"))
    _not_found(lambda: RelationService(session).relations(value))
    with pytest.raises(DomainError):
        LinearIssueService(session).create(pa.id, "x", parent_id=value)
    with pytest.raises(DomainError):
        LinearIssueService(session).create(pa.id, "x", label_ids=[value])


def test_dates_are_parsed_before_they_reach_the_driver(session, world):
    a, _, pa, *_ = world
    milestones, initiatives = MilestoneService(session), InitiativeService(session)
    assert milestones.create(pa.id, "M1", target_date="2027-01-31").target_date == date(2027, 1, 31)
    for bad in ("2027-02-30", "soon", 20270131):
        with pytest.raises(DomainError):
            milestones.create(pa.id, f"M-{bad}", target_date=bad)
        with pytest.raises(DomainError):
            initiatives.create(a.id, "I", target_date=bad)
    with pytest.raises(DomainError):
        milestones.create(pa.id, "M2", sort_order="nan")
    initiative = initiatives.create(a.id, "I", target_date="2027-03-01")
    assert initiatives.update(initiative.uuid, target_date="2027-04-01").target_date == date(2027, 4, 1)


def test_create_and_update_set_labels_and_milestone_in_one_transaction(session, world):
    a, b, pa, pb, a1, b1, la, lb = world
    svc = LinearIssueService(session)
    milestone = MilestoneService(session).create(pa.id, "R1")
    other_milestone = MilestoneService(session).create(pb.id, "B-R1")
    before = session.query(Issue).count()
    with pytest.raises(DomainError):
        svc.create(pa.id, "atomic", label_ids=[la.id], milestone_id=other_milestone.id)
    assert session.query(Issue).count() == before  # nothing half-written
    issue = svc.create(pa.id, "atomic", label_ids=[la.id, la.id], milestone_id=milestone.id, actor="api-key:a")
    assert [link.label.name for link in issue.label_links] == ["a-label"] and issue.milestone_id == milestone.id
    stamp = issue.updated_at
    svc.update(issue.id, label_ids=[], milestone_id=None, actor="api-key:a")
    session.refresh(issue)
    assert issue.label_links == [] and issue.milestone_id is None and issue.updated_at >= stamp
    kinds = {e.event_type for e in session.query(IssueEvent).filter_by(issue_id=issue.id)}
    assert {"created", "labels", "milestone"} <= kinds
    assert session.query(IssueLabelLink).filter_by(issue_id=issue.id).count() == 0


def test_a_no_op_update_writes_no_event(session, world):
    a1, la = world[4], world[6]
    svc = LinearIssueService(session)
    svc.update(a1.id, label_ids=[la.id])
    count = session.query(IssueEvent).filter_by(issue_id=a1.id).count()
    svc.update(a1.id, label_ids=[la.id], title="A1", parent_id=None)
    assert session.query(IssueEvent).filter_by(issue_id=a1.id).count() == count


def test_parse_identifier_survives_thousands_of_digits():
    from issue_tracker.domain.linear import parse_identifier

    assert parse_identifier("wea-0009001") == ("WEA", 9001)
    assert parse_identifier("WEA-" + "9" * 5000) == ("WEA", 10**18)
    assert parse_identifier("WEA-" + "0" * 5000 + "7") == ("WEA", 7)
    assert parse_identifier("WEA-") is None and parse_identifier("-1") is None


def test_identifier_lookups_past_int32_are_not_found(session, world):
    a = world[0]
    for value in ("WEA-" + "9" * 5000, f"WEA-{2**31}", "WEA-" + "9" * 19):
        _not_found(lambda v=value: LinearIssueService(session).get_by_identifier(v, team_id=a.id))


def test_label_count_is_capped(session, world):
    a, _, pa, _, a1, *_ = world
    labels = LabelService(session)
    many = [labels.create(a.id, f"l{n}").id for n in range(101)]
    with pytest.raises(DomainError, match="at most 100"):
        LinearIssueService(session).create(pa.id, "x", label_ids=many)
    with pytest.raises(DomainError, match="at most 100"):
        LinearIssueService(session).update(a1.id, label_ids=many)
    assert len(LinearIssueService(session).update(a1.id, label_ids=many[:100]).label_links) == 100
