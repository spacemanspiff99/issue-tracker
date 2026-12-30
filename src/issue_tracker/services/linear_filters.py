"""Linear filter comparators evaluated in Python, for small team-scoped lists (ADR 0204 §4).

Used where the candidate set is already loaded and tiny (the caller's team, its projects). The
SQL equivalents for issues live in services.issue_search. Semantics match: every operator present
must hold; string matching is case-sensitive except eqIgnoreCase.
"""

from __future__ import annotations

from collections.abc import Mapping

from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import canonical_uuid


def match_string(comp: object, value: str | None) -> bool:
    if not isinstance(comp, Mapping):
        raise DomainError("String filter is not valid")
    for op, expected in comp.items():
        if expected is None:
            continue
        if op == "null":
            ok = (value is None) == bool(expected)
        elif op in ("in", "nin"):
            members = _strings(expected)
            ok = (value in members) if op == "in" else (value not in members)
        elif not isinstance(expected, str):
            raise DomainError(f"String comparator {op} is not valid")
        elif op == "eq":
            ok = value == expected
        elif op == "neq":
            ok = value != expected
        elif op == "startsWith":
            ok = value is not None and value.startswith(expected)
        elif op == "eqIgnoreCase":
            ok = value is not None and value.lower() == expected.lower()
        else:
            raise DomainError(f"String comparator {op} is not supported")
        if not ok:
            return False
    return True


def match_id(comp: object, value: str) -> bool:
    """IDComparator against a uuid; ids are compared in canonical form."""
    if not isinstance(comp, Mapping):
        raise DomainError("ID filter is not valid")
    for op, expected in comp.items():
        if expected is None:
            continue
        values = [expected] if op in ("eq", "neq") else _strings(expected)
        hit = value in {canonical_uuid(str(v)) for v in values}
        if (op in ("eq", "in") and not hit) or (op in ("neq", "nin") and hit):
            return False
    return True


def _strings(values: object) -> list[str]:
    if isinstance(values, str) or not isinstance(values, list | tuple):
        raise DomainError("Filter list is not valid")
    if not all(isinstance(v, str) for v in values):
        raise DomainError("Filter list is not valid")
    return list(values)
