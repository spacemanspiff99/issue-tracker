"""Team labels and issue labelling (ADR 0204, issue 0191)."""

from __future__ import annotations

import re
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.models import Issue, IssueLabelLink, Label, Team
from issue_tracker.repositories.store import record_event
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import cap_actor, reject_nul

_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class LabelService:
    def __init__(self, session: Session):
        self.session = session

    def create(
        self, team_id: int, name: str, color: str = "#95a2b3", description: str | None = None
    ) -> Label:
        if self.session.get(Team, team_id) is None:
            raise DomainError("Team was not found")
        name = (name or "").strip()
        if not name:
            raise DomainError("Label name is required")
        reject_nul(name, "Label name")  # PostgreSQL would raise a driver DataError
        reject_nul(description, "Label description")
        if len(name) > 80:
            raise DomainError("Label name must be 80 characters or fewer")
        if not _COLOR_RE.match(color or ""):
            raise DomainError("Label color must look like #aabbcc")
        if self._find(team_id, name) is not None:
            raise DomainError(f"Label '{name}' already exists in this team")
        label = Label(team_id=team_id, name=name, color=color, description=description or None)
        self.session.add(label)
        try:
            self.session.commit()
        except IntegrityError as exc:  # concurrent create of the same name
            self.session.rollback()
            raise DomainError(f"Label '{name}' already exists in this team") from exc
        return label

    def list(self, team_id: int) -> list[Label]:
        return list(
            self.session.scalars(select(Label).where(Label.team_id == team_id).order_by(func.lower(Label.name)))
        )

    def get(self, team_id: int, name_or_uuid: str) -> Label:
        needle = (name_or_uuid or "").strip()
        if "\x00" in needle:  # no stored name or uuid contains NUL; PostgreSQL would raise a DataError
            raise DomainError("Label was not found in this team")
        label = self.session.scalar(select(Label).where(Label.team_id == team_id, Label.uuid == needle))
        label = label or self._find(team_id, needle)
        if label is None:
            raise DomainError(f"Label '{name_or_uuid}' was not found in this team")
        return label

    def set_issue_labels(self, issue_id: int, label_ids: list[int], actor: str | None = None) -> Issue:
        """Replace the issue's labels (Linear issueUpdate labelIds semantics)."""
        actor = cap_actor(actor)  # capped to IssueEvent.actor; NUL bytes refused
        issue = self._linear_issue(issue_id)
        labels = self._team_labels(issue, label_ids)
        before = sorted(link.label.name for link in issue.label_links)
        issue.label_links = [IssueLabelLink(label=label) for label in labels]
        self._log(issue, before, actor)
        return issue

    def add_issue_labels(self, issue_id: int, label_ids: list[int], actor: str | None = None) -> Issue:
        actor = cap_actor(actor)  # capped to IssueEvent.actor; NUL bytes refused
        issue = self._linear_issue(issue_id)
        labels = self._team_labels(issue, label_ids)
        before = sorted(link.label.name for link in issue.label_links)
        have = {link.label_id for link in issue.label_links}
        for label in labels:
            if label.id not in have:
                issue.label_links.append(IssueLabelLink(label=label))
        self._log(issue, before, actor)
        return issue

    def remove_issue_labels(self, issue_id: int, label_ids: list[int], actor: str | None = None) -> Issue:
        actor = cap_actor(actor)  # capped to IssueEvent.actor; NUL bytes refused
        issue = self._linear_issue(issue_id)
        before = sorted(link.label.name for link in issue.label_links)
        drop = set(label_ids)
        issue.label_links = [link for link in issue.label_links if link.label_id not in drop]
        self._log(issue, before, actor)
        return issue

    def issue_labels(self, issue: Issue) -> list[Label]:
        return sorted((link.label for link in issue.label_links), key=lambda label: label.name.lower())

    def _find(self, team_id: int, name: str) -> Label | None:
        if "\x00" in name:
            return None
        return self.session.scalar(
            select(Label).where(Label.team_id == team_id, func.lower(Label.name) == name.strip().lower())
        )

    def _linear_issue(self, issue_id: int) -> Issue:
        issue = self.session.get(Issue, issue_id)
        if issue is None:
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team; legacy issues keep their JSON labels")
        return issue

    def _team_labels(self, issue: Issue, label_ids: list[int]) -> list[Label]:
        labels = []
        for label_id in dict.fromkeys(label_ids):
            label = self.session.get(Label, label_id)
            if label is None or label.team_id != issue.team_id:
                raise DomainError("Label was not found in this issue's team")
            labels.append(label)
        return labels

    def _log(self, issue: Issue, before: list[str], actor: str | None) -> None:
        self.session.flush()
        after = sorted(link.label.name for link in issue.label_links)
        if after != before:
            # Link rows do not touch the issues row, so bump updated_at here (ADR 0204 §2).
            issue.updated_at = datetime.now(UTC)
            message = f"Labels changed from [{', '.join(before)}] to [{', '.join(after)}]"
            record_event(self.session, issue.id, "labels", message, actor)
        self.session.commit()
