"""Linear issue relations (ADR 0204, issue 0193).

relations(issue) are edges where the issue is the source; inverse_relations(issue) are edges where
it is the target. A repeated (source, target, type) create is an error, as in Linear. Only blocks
edges are checked for cycles. Legacy issue_dependencies keep their own contract.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from issue_tracker.domain.models import RELATION_TYPES, Issue, IssueRelation
from issue_tracker.repositories.store import record_event
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import canonical_uuid, cap_actor


def _ident(issue: Issue) -> str:
    return f"{issue.team.key}-{issue.number}" if issue.team is not None else str(issue.id)


class RelationService:
    def __init__(self, session: Session):
        self.session = session

    def create(self, issue_id: int, related_issue_id: int, type_: str, actor: str | None = None) -> IssueRelation:
        if type_ not in RELATION_TYPES:
            raise DomainError(f"Relation type must be one of {', '.join(RELATION_TYPES)}")
        source = self._linear_issue(issue_id)
        target = self._linear_issue(related_issue_id)
        if source.id == target.id:
            raise DomainError("An issue cannot be related to itself")
        if source.team_id != target.team_id:
            raise DomainError("Related issues must be in the same team")
        if self._find(source.id, target.id, type_) is not None:
            raise DomainError(f"{_ident(source)} already has a '{type_}' relation to {_ident(target)}")
        if type_ == "blocks" and self._blocks_path(start=target.id, goal=source.id):
            raise DomainError("This blocks relation would create a cycle")
        actor = cap_actor(actor)
        relation = IssueRelation(issue_id=source.id, related_issue_id=target.id, type=type_)
        self.session.add(relation)
        try:
            self.session.flush()
        except IntegrityError as exc:  # a concurrent create of the same edge
            self.session.rollback()
            raise DomainError(f"{_ident(source)} already has a '{type_}' relation to {_ident(target)}") from exc
        except SQLAlchemyError:
            self.session.rollback()
            raise
        try:
            message = f"Relation {type_} {_ident(source)} -> {_ident(target)} added ({relation.uuid})"
            record_event(self.session, source.id, "relation", message, actor)
            record_event(self.session, target.id, "relation", message, actor)
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise
        return relation

    def delete(self, relation_uuid: str, actor: str | None = None) -> None:
        relation = self.get(relation_uuid)
        source, target = relation.issue, relation.related_issue
        if relation.type == "duplicate" and source.state is not None and source.state.type == "duplicate":
            raise DomainError(f"{_ident(source)} is in a duplicate state; move it out before removing the relation")
        actor = cap_actor(actor)
        message = f"Relation {relation.type} {_ident(source)} -> {_ident(target)} removed ({relation.uuid})"
        try:
            self.session.delete(relation)
            record_event(self.session, source.id, "relation", message, actor)
            record_event(self.session, target.id, "relation", message, actor)
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise

    def get(self, relation_uuid: str) -> IssueRelation:
        key = canonical_uuid(relation_uuid)  # garbage (e.g. NUL bytes) never reaches the driver
        relation = None if key is None else self.session.scalar(select(IssueRelation).where(IssueRelation.uuid == key))
        if relation is None:
            raise DomainError("Relation was not found")
        return relation

    def relations(self, issue_id: int) -> list[IssueRelation]:
        issue = self._linear_issue(issue_id)
        stmt = select(IssueRelation).where(IssueRelation.issue_id == issue.id).order_by(IssueRelation.id)
        return list(self.session.scalars(stmt))

    def inverse_relations(self, issue_id: int) -> list[IssueRelation]:
        issue = self._linear_issue(issue_id)
        return list(
            self.session.scalars(
                select(IssueRelation).where(IssueRelation.related_issue_id == issue.id).order_by(IssueRelation.id)
            )
        )

    def _find(self, source_id: int, target_id: int, type_: str) -> IssueRelation | None:
        return self.session.scalar(
            select(IssueRelation).where(
                IssueRelation.issue_id == source_id,
                IssueRelation.related_issue_id == target_id,
                IssueRelation.type == type_,
            )
        )

    def _blocks_path(self, start: int, goal: int) -> bool:
        """Is there a chain of blocks edges start -> ... -> goal?"""
        seen: set[int] = set()
        frontier = [start]
        while frontier:
            node = frontier.pop()
            if node == goal:
                return True
            if node in seen:
                continue
            seen.add(node)
            frontier.extend(
                self.session.scalars(
                    select(IssueRelation.related_issue_id).where(
                        IssueRelation.issue_id == node, IssueRelation.type == "blocks"
                    )
                )
            )
        return False

    def _linear_issue(self, issue_id: int) -> Issue:
        issue = self.session.get(Issue, issue_id)
        if issue is None:
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team; legacy issues use dependencies")
        return issue
