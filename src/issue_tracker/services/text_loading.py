"""Keep large text columns out of bulk reads (issue 0197 review 3, B4).

Issue descriptions, comment bodies and a few other columns have no length cap. A caller that reads
many rows and does not always need them calls ``defer_large_text`` on its session: every ORM SELECT
on that session then leaves those columns out, including relationship loads. ``load_text`` reads one
column for a list of objects in a single query, after checking its size. Sessions that never call
``defer_large_text`` (web pages, the stdio MCP server, CLI) are not affected.
"""

from __future__ import annotations

from sqlalchemy import LargeBinary, cast, event, func, inspect, select
from sqlalchemy.orm import Load, ORMExecuteState, Session
from sqlalchemy.orm.attributes import set_committed_value

from issue_tracker.domain.models import Comment, Initiative, Issue, Label, ProjectMilestone

LARGE_TEXT: dict[type, tuple[str, ...]] = {
    Issue: ("description", "summary", "proposed_approach", "acceptance_criteria", "close_note"),
    Comment: ("body",),
    Label: ("description",),
    ProjectMilestone: ("description",),
    Initiative: ("content",),
}


def defer_large_text(session: Session) -> None:
    """Leave large text columns out of this session's SELECTs until something asks for them."""
    if not event.contains(session, "do_orm_execute", _defer):
        event.listen(session, "do_orm_execute", _defer)


def _defer(state: ORMExecuteState) -> None:
    if not state.is_select or state.is_column_load:  # a column load is the request for the text
        return
    entities = {d["entity"] for d in state.statement.column_descriptions if d["expr"] is d["entity"]}
    options = [
        _from_root(state, entity).defer(getattr(entity, name))
        for entity in entities
        for name in LARGE_TEXT.get(entity, ())
    ]
    if options:
        state.statement = state.statement.options(*options)


def _from_root(state: ORMExecuteState, entity: type) -> Load:
    """A loader option root for ``entity`` in this statement.

    A relationship load matches options against its whole path (Issue -> Issue.milestone ->
    ProjectMilestone), so an option that starts at the loaded entity would be ignored.
    """
    path = state.loader_strategy_path if state.is_relationship_load else None
    if path is None:
        return Load(entity)
    steps = list(path.path)  # mapper, relationship, mapper, relationship, ...
    load = Load(steps[0].class_)
    for relationship in steps[1::2]:
        load = load.defaultload(relationship.class_attribute)
    return load


def load_text(session: Session, objects: list, name: str, max_bytes: int) -> int | None:
    """Load column ``name`` for every object that lacks it, in one query.

    Returns the bytes read, or None, reading no text, when the stored values add up to more than
    max_bytes. Objects of a type with no large column of that name are left alone.
    """
    pending = {}
    for obj in objects:
        if name in LARGE_TEXT.get(type(obj), ()) and name in inspect(obj).unloaded:
            pending[id(obj)] = obj
    if not pending:
        return 0
    model = type(next(iter(pending.values())))
    column = getattr(model, name)
    ids = list({obj.id for obj in pending.values()})
    if session.get_bind().dialect.name == "postgresql":
        size = func.octet_length(column)
    else:  # SQLite: length() of a blob counts bytes
        size = func.length(cast(column, LargeBinary))
    total = session.scalar(select(func.coalesce(func.sum(size), 0)).where(model.id.in_(ids)))
    if total > max_bytes:
        return None
    values = dict(session.execute(select(model.id, column).where(model.id.in_(ids))).all())
    for obj in pending.values():
        set_committed_value(obj, name, values.get(obj.id))
    return total
