"""Pure mappings between Linear's model and this tracker's storage (ADR 0204)."""

from __future__ import annotations

import re

from issue_tracker.domain.enums import IssueStatus

# Linear priority integers <-> stored priority strings. "normal" stays the stored spelling for 3,
# so Linear issues and legacy issues share one vocabulary.
PRIORITY_TO_STORED = {0: "none", 1: "urgent", 2: "high", 3: "normal", 4: "low"}
STORED_TO_PRIORITY = {"none": 0, "urgent": 1, "high": 2, "normal": 3, "medium": 3, "low": 4}
PRIORITY_LABELS = {0: "No priority", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}

STATE_TYPE_TO_STATUS = {
    "triage": IssueStatus.BACKLOG,
    "backlog": IssueStatus.BACKLOG,
    "unstarted": IssueStatus.BACKLOG,
    "started": IssueStatus.IN_PROGRESS,
    "completed": IssueStatus.DONE,
    "canceled": IssueStatus.CANCELLED,
    "duplicate": IssueStatus.CANCELLED,
}
TERMINAL_STATE_TYPES = frozenset({"completed", "canceled", "duplicate"})

_IDENTIFIER_RE = re.compile(r"^([A-Za-z][A-Za-z0-9]*)-(\d+)$")
_TEAM_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]{0,19}$")


def priority_to_stored(value: int) -> str:
    if value not in PRIORITY_TO_STORED:
        raise ValueError(f"Priority must be 0-4, got {value!r}")
    return PRIORITY_TO_STORED[value]


def stored_to_priority(value: str | None) -> int:
    return STORED_TO_PRIORITY.get((value or "").strip().lower(), 0)


def status_for_state_type(state_type: str) -> IssueStatus:
    return STATE_TYPE_TO_STATUS[state_type]


def parse_identifier(value: str) -> tuple[str, int] | None:
    """Split 'WEA-9001' into ('WEA', 9001); None when it is not an identifier.

    A number longer than 18 digits comes back as 10**18, which no issue has: int() of thousands of
    digits raises ValueError (Python's int-conversion limit), and callers must answer "not found".
    """
    match = _IDENTIFIER_RE.match(value.strip())
    if not match:
        return None
    digits = match.group(2).lstrip("0") or "0"
    return match.group(1).upper(), int(digits) if len(digits) <= 18 else 10**18


def valid_team_key(key: str) -> bool:
    return bool(_TEAM_KEY_RE.match(key))
