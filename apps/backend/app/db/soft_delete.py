# luxarch:soft-delete asset v2 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit soft-delete`.
"""Soft delete, one mechanism: every ORM statement hides soft-deleted rows unless it opts in.

Emitted by ``luxarch --emit soft-delete``. Drop it in beside the module that builds the app's
sessions (``app/db/soft_delete.py``). Enforced by ``fw.soft_delete_mixin``,
``fw.soft_delete_no_hand_filter``, ``fw.soft_delete_wired`` and ``fw.soft_delete_partial_unique``;
the migration path is ``luxarch --playbook soft-delete``.

Declare soft delete with the mixin, and nothing else:

    from app.db.soft_delete import SoftDeleteMixin, live_unique

    class Customer(SoftDeleteMixin, Base):
        __tablename__ = "customers"
        __table_args__ = (live_unique("uq_customers_email", "email"),)
        email: Mapped[str] = mapped_column(String(320))

Wire it once, in the module that builds the session factory, right after the factory:

    AsyncSessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    install_soft_delete(AsyncSessionLocal)

What the session then does, for every model that inherits ``SoftDeleteMixin``:

- Every ORM SELECT gets ``deleted_at IS NULL``: ``select(Model)``, a join, a subquery, a count,
  ``session.get(Model, id)`` when the row is not already in the session, and every relationship
  load, whichever strategy loads it (lazy, ``selectinload``, ``joinedload``, a ``secondary`` link).
- A bulk ``update(Model)`` / ``delete(Model)`` run through the session touches live rows only.
- A statement that must see deleted rows says so: ``.execution_options(include_deleted=True)``, or
  ``session.get(Model, id, execution_options={"include_deleted": True})``. The option covers that
  statement and its eager loads (``selectinload``, ``joinedload``); a lazy load fired later is a new
  statement and hides deleted rows again.
- Refreshing an object already loaded (an expired attribute, ``session.refresh``) is not filtered,
  so an object stays usable after it is soft-deleted and committed.
- Not covered: a row already in the session's identity map (``session.get`` and a many-to-one lazy
  load return it without SQL), and SQL that does not go through the ORM session (``text()``,
  ``connection.execute``). Those are not the form; the playbook lists them.

Delete and undelete are column writes (``row.soft_delete()``, ``row.restore()``), flushed by the
session's owner, so a restore brings back every link and reference the row had. A unique natural
key on a soft-deletable table is ``live_unique(...)``: a partial unique index over live rows only, so
a deleted row neither blocks a new one nor collides on restore. Its columns may be expressions
(``text("lower(email)")``), ``where=`` narrows it further, and dialect options pass through
(``postgresql_nulls_not_distinct=True``). An upsert on it names the index by its columns and
predicate, never by ``constraint=``: ``on_conflict_do_update(index_elements=[...],
index_where=text(LIVE_ROWS), ...)``.
"""

from __future__ import annotations

import weakref
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, DateTime, Index, TextClause, and_, event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import (
    Mapped,
    ORMExecuteState,
    Session,
    mapped_column,
    sessionmaker,
    with_loader_criteria,
)

# The execution option a statement carries to see soft-deleted rows.
INCLUDE_DELETED = "include_deleted"
# The predicate of every partial unique index over live rows.
LIVE_ROWS = "deleted_at IS NULL"


class SoftDeleteMixin:
    """The only way a model declares soft delete: inherit it, never declare ``deleted_at`` by hand."""

    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=None
    )

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None

    def soft_delete(self, when: datetime | None = None) -> None:
        """Mark the row deleted (a column write; the session's owner commits it). Deleting a row
        already deleted keeps its first time."""
        if self.deleted_at is None:
            self.deleted_at = when if when is not None else datetime.now(UTC)

    def restore(self) -> None:
        """Undelete the row: every link and reference it had is live again."""
        self.deleted_at = None


def live_unique(
    name: str,
    *columns: str | ColumnElement[Any] | TextClause,
    where: ColumnElement[bool] | TextClause | None = None,
    **dialect_kw: Any,
) -> Index:
    """A unique natural key over live rows only, for a soft-deletable model's ``__table_args__``.

    A column is a name or an expression (``text("lower(email)")`` keeps a case-insensitive key).
    ``where`` narrows the key further and is ANDed with the live-rows predicate: an expression the model
    writes (``text("email_key <> ''")``, ``Model.kind == "x"``), never a string handed in.
    Dialect options pass through (``postgresql_nulls_not_distinct=True``)."""
    live: ColumnElement[bool] | TextClause = text(LIVE_ROWS)
    if where is not None:
        live = and_(text(LIVE_ROWS), where)
    return Index(
        name,
        *columns,
        unique=True,
        postgresql_where=live,
        sqlite_where=live,
        **dialect_kw,
    )


def _hide_soft_deleted(state: ORMExecuteState) -> None:
    if state.is_column_load or state.execution_options.get(INCLUDE_DELETED, False):
        return
    if not (state.is_select or state.is_update or state.is_delete):
        return
    state.statement = state.statement.options(
        with_loader_criteria(
            SoftDeleteMixin,
            lambda cls: cls.deleted_at.is_(None),
            include_aliases=True,
        )
    )


# The session classes the filter is installed on. A weak set holds the classes themselves:
# `event.contains` answers by object id, and a collected factory's id reused by a new one read as
# already installed, leaving the new factory unfiltered.
_INSTALLED: weakref.WeakSet[type[Session]] = weakref.WeakSet()


def install_soft_delete(
    factory: sessionmaker[Any] | async_sessionmaker[Any],
) -> None:
    """Register the filter on the sessions this factory makes (an ``async_sessionmaker``'s through
    the sync session under each ``AsyncSession``). Installing twice is a no-op."""
    if isinstance(factory, async_sessionmaker):
        base: type[Session] = factory.kw.get(
            "sync_session_class", AsyncSession.sync_session_class
        )
        if base in _INSTALLED:
            return
        sync_class = type("SoftDeleteSession", (base,), {})
        event.listen(sync_class, "do_orm_execute", _hide_soft_deleted)
        _INSTALLED.add(sync_class)
        factory.configure(sync_session_class=sync_class)
        return
    if not isinstance(factory, sessionmaker):
        raise TypeError(
            f"install_soft_delete takes a sessionmaker or an async_sessionmaker, not {type(factory).__name__}"
        )
    if factory.class_ not in _INSTALLED:
        event.listen(factory, "do_orm_execute", _hide_soft_deleted)
        _INSTALLED.add(factory.class_)
