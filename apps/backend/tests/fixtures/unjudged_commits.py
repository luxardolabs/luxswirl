"""The commits that changed something and were judged by no condition."""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager

from app.db import conditions_of
from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, Session, UOWTransaction

_WRITE = re.compile(r"\s*(?:insert into|update|delete from)\s+\"?(\w+)", re.IGNORECASE)
_WRITTEN = "tables_written"
# Set once the session was seen held to something, which `settle` may take away again.
_HELD = "was_held"


def _note(session: Session, table: str) -> None:
    session.info.setdefault(_WRITTEN, set()).add(table)
    _look(session)


def _look(session: Session) -> None:
    if conditions_of(session):
        session.info[_HELD] = True


@contextmanager
def unjudged_commits() -> Iterator[list[set[str]]]:
    """Fills with the tables of each transaction that wrote and committed while its
    session had been left nothing to judge (`app/db/commit_conditions.py`)."""
    found: list[set[str]] = []

    def executed(state: ORMExecuteState) -> None:
        _look(state.session)
        if state.is_select:
            return
        table = getattr(state.statement, "table", None)
        written = _WRITE.match(str(state.statement)) if table is None else None
        if table is not None or written is not None:
            _note(state.session, table.name if written is None else written[1])

    def flushing(
        session: Session, _context: UOWTransaction, _instances: object
    ) -> None:
        changed = [row for row in session.dirty if session.is_modified(row)]
        for row in [*session.new, *session.deleted, *changed]:
            _note(session, row.__tablename__)

    def committing(session: Session) -> None:
        # The flush of the commit itself comes after this event.
        session.flush()
        written = session.info.pop(_WRITTEN, set())
        if written and _HELD not in session.info:
            found.append(written)

    listeners = [
        ("do_orm_execute", executed),
        ("before_flush", flushing),
        ("before_commit", committing),
    ]
    for name, listener in listeners:
        event.listen(Session, name, listener)
    try:
        yield found
    finally:
        for name, listener in listeners:
            event.remove(Session, name, listener)
