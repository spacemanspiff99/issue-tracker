"""Set up the Linear-mode workspace the owner starts from (issue 0188, ADR 0204 §2).

Safe to run again: an existing team is never changed (so next_number is never reset), existing
projects are skipped, and labels are seeded only together with a new team, so a label the owner
renamed does not come back.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.models import Project, Team
from issue_tracker.services.labels import LabelService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError

TEAM_KEY = "WEA"
TEAM_NAME = "WEA"
DEFAULT_STATE = "Pending"
FIRST_NUMBER = 9001
PROJECT_NAMES = ("weather-app", "matterhub", "relay67")
# Only names written out in the repo: sprint 0180 (release-7.1, owner-action) and the relay67
# trace fixture (claude-session). Labels are team-wide (ADR 0204 §3); there are no per-project sets.
SEED_LABELS = ("claude-session", "owner-action", "release-7.1")


@dataclass
class SetupResult:
    created_team: bool = False
    created_projects: list[str] = field(default_factory=list)
    # Project names already taken by a legacy project or another team; those are left untouched.
    conflicts: list[str] = field(default_factory=list)


def setup_linear_workspace(session: Session) -> SetupResult:
    result = SetupResult()
    teams = TeamService(session)
    team = session.scalar(select(Team).where(Team.key == TEAM_KEY))
    if team is None:
        try:
            team = teams.create_team(TEAM_KEY, TEAM_NAME, WEA_STATES, DEFAULT_STATE, next_number=FIRST_NUMBER)
        except IntegrityError as exc:  # a concurrent run created it first
            session.rollback()
            raise DomainError("Setup is already running; reload the page") from exc
        result.created_team = True
        labels = LabelService(session)
        for name in SEED_LABELS:
            labels.create(team.id, name)
    for name in PROJECT_NAMES:
        existing = session.scalar(select(Project).where(Project.name == name))
        if existing is None:
            teams.create_project(team.id, name)
            result.created_projects.append(name)
        elif existing.team_id != team.id:
            result.conflicts.append(name)
    return result
