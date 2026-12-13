"""Linear issue relations (ADR 0204, issue 0193)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from issue_tracker.domain.enums import IssueStatus
from issue_tracker.domain.models import IssueEvent
from issue_tracker.services import relations as relations_module
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError, IssueService, ProjectService


@pytest.fixture
def world(session):
    teams = TeamService(session)
    wea = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    oth = teams.create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
    project = teams.create_project(wea.id, "weather-app")
    other_project = teams.create_project(oth.id, "other")
    service = LinearIssueService(session)
    a, b, c = (service.create(project.id, t) for t in ("A", "B", "C"))
    stranger = service.create(other_project.id, "Stranger")
    return wea, a, b, c, stranger


def test_relations_and_inverse_relations(session, world):
    _, a, b, c, _ = world
    rel = RelationService(session)
    blocks = rel.create(a.id, b.id, "blocks")
    related = rel.create(a.id, c.id, "related")

    assert [r.uuid for r in rel.relations(a.id)] == [blocks.uuid, related.uuid]
    assert [r.uuid for r in rel.inverse_relations(b.id)] == [blocks.uuid]
    assert rel.relations(b.id) == [] and rel.inverse_relations(a.id) == []
    assert len(blocks.uuid) == 36


def test_repeat_create_is_an_error_but_other_types_and_reverse_are_allowed(session, world):
    _, a, b, _, _ = world
    rel = RelationService(session)
    rel.create(a.id, b.id, "related")
    with pytest.raises(DomainError):
        rel.create(a.id, b.id, "related")
    rel.create(b.id, a.id, "related")
    rel.create(a.id, b.id, "blocks")


@pytest.mark.parametrize("kind", ["self", "team", "type", "legacy"])
def test_invalid_edges(session, world, kind):
    _, a, b, _, stranger = world
    rel = RelationService(session)
    with pytest.raises(DomainError):
        if kind == "self":
            rel.create(a.id, a.id, "related")
        elif kind == "team":
            rel.create(a.id, stranger.id, "blocks")
        elif kind == "type":
            rel.create(a.id, b.id, "parent")
        else:
            legacy = IssueService(session).create_issue(ProjectService(session).create_project("T").id, "L", "- [ ] ac")
            rel.create(a.id, legacy.id, "related")


def test_blocks_cycles_are_rejected_but_related_cycles_are_fine(session, world):
    _, a, b, c, _ = world
    rel = RelationService(session)
    rel.create(a.id, b.id, "blocks")
    rel.create(b.id, c.id, "blocks")
    with pytest.raises(DomainError):
        rel.create(c.id, a.id, "blocks")
    rel.create(c.id, a.id, "related")


def test_delete_removes_from_both_views(session, world):
    _, a, b, _, _ = world
    rel = RelationService(session)
    edge = rel.create(a.id, b.id, "blocks")
    rel.delete(edge.uuid)
    assert rel.relations(a.id) == [] and rel.inverse_relations(b.id) == []
    with pytest.raises(DomainError):
        rel.delete(edge.uuid)


def test_duplicate_state_needs_a_duplicate_relation_and_keeps_it(session, world):
    wea, a, b, _, _ = world
    issues = LinearIssueService(session)
    duplicate = TeamService(session).get_state(wea.id, "Duplicate")
    rel = RelationService(session)

    rel.create(b.id, a.id, "related")
    with pytest.raises(DomainError):
        issues.update(b.id, state_id=duplicate.id)
    edge = rel.create(b.id, a.id, "duplicate")
    with pytest.raises(DomainError):  # the canonical issue is not the duplicate
        issues.update(a.id, state_id=duplicate.id)
    issues.update(b.id, state_id=duplicate.id, actor="mcp")
    assert b.status == IssueStatus.CANCELLED and b.closed_at is not None

    with pytest.raises(DomainError):
        rel.delete(edge.uuid)
    issues.update(b.id, state_id=TeamService(session).get_state(wea.id, "Planned").id)
    rel.delete(edge.uuid)


def _relation_events(session, issue_id):
    stmt = select(IssueEvent).where(IssueEvent.issue_id == issue_id, IssueEvent.event_type == "relation")
    return list(session.scalars(stmt.order_by(IssueEvent.id)))


def test_long_actor_is_capped_on_create_and_delete(session, world):
    _, a, b, _, _ = world
    rel = RelationService(session)
    edge = rel.create(a.id, b.id, "related", actor="  " + "x" * 200 + "  ")
    rel.delete(edge.uuid, actor="y" * 200)

    for issue_id in (a.id, b.id):
        assert [e.actor for e in _relation_events(session, issue_id)] == ["x" * 120, "y" * 120]
    # The session is still usable after the writes.
    assert rel.create(a.id, b.id, "blocks").type == "blocks"


def test_blank_actor_becomes_none(session, world):
    _, a, b, _, _ = world
    rel = RelationService(session)
    edge = rel.create(a.id, b.id, "related", actor="   ")
    rel.delete(edge.uuid, actor="")
    assert [e.actor for e in _relation_events(session, a.id)] == [None, None]


@pytest.mark.parametrize("bad", ["abc\x00def", "\x00", "a" * 5000, "not-a-uuid", "12345678-1234-1234-1234-12345678901"])
def test_garbage_relation_uuid_is_a_domain_error(session, world, bad):
    _, a, b, _, _ = world
    rel = RelationService(session)
    edge = rel.create(a.id, b.id, "blocks")
    with pytest.raises(DomainError, match="Relation was not found"):
        rel.get(bad)
    with pytest.raises(DomainError, match="Relation was not found"):
        rel.delete(bad)
    # The session stays usable after each refusal.
    assert [r.uuid for r in rel.relations(a.id)] == [edge.uuid]
    rel.create(a.id, b.id, "related")


def test_uppercase_and_padded_relation_uuid_still_resolves(session, world):
    _, a, b, _, _ = world
    rel = RelationService(session)
    edge = rel.create(a.id, b.id, "blocks")
    assert rel.get(edge.uuid.upper()).id == edge.id
    assert rel.get(f"  {edge.uuid}  ").id == edge.id
    rel.delete(edge.uuid.upper())
    assert rel.relations(a.id) == []


def test_create_rolls_back_and_reraises_on_database_error(session, world, monkeypatch):
    _, a, b, _, _ = world

    def boom(*args, **kwargs):
        raise SQLAlchemyError("simulated failure")

    monkeypatch.setattr(relations_module, "record_event", boom)
    with pytest.raises(SQLAlchemyError):
        RelationService(session).create(a.id, b.id, "blocks", actor="mcp")
    monkeypatch.undo()
    rel = RelationService(session)
    assert rel.relations(a.id) == []
    assert rel.create(a.id, b.id, "blocks").type == "blocks"


def test_delete_rolls_back_and_reraises_on_database_error(session, world, monkeypatch):
    _, a, b, _, _ = world
    rel = RelationService(session)
    edge = rel.create(a.id, b.id, "blocks")
    uuid = edge.uuid

    def boom(*args, **kwargs):
        raise SQLAlchemyError("simulated failure")

    monkeypatch.setattr(relations_module, "record_event", boom)
    with pytest.raises(SQLAlchemyError):
        rel.delete(uuid, actor="mcp")
    monkeypatch.undo()
    assert rel.get(uuid).type == "blocks"
    rel.delete(uuid)
    assert rel.relations(a.id) == []
