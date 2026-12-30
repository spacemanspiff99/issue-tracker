"""Edit a team label (issue 0188). Creation stays in services.labels."""

from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.models import Label
from issue_tracker.services.labels import LabelService
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import reject_nul

_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def update_label(
    session: Session, team_id: int, label_uuid: str, *, name: str, color: str, description: str | None
) -> Label:
    label = LabelService(session).get_by_uuid(label_uuid, team_id=team_id)
    name = (name or "").strip()
    if not name:
        raise DomainError("Label name is required")
    reject_nul(name, "Label name")
    reject_nul(description, "Label description")
    if len(name) > 80:
        raise DomainError("Label name must be 80 characters or fewer")
    if not _COLOR_RE.match(color or ""):
        raise DomainError("Label color must look like #aabbcc")
    clash = session.scalar(
        select(Label.id).where(Label.team_id == team_id, func.lower(Label.name) == name.lower(), Label.id != label.id)
    )
    if clash is not None:
        raise DomainError(f"Label '{name}' already exists in this team")
    label.name, label.color, label.description = name, color, (description or "").strip() or None
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise DomainError(f"Label '{name}' already exists in this team") from exc
    return label
