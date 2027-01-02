"""The database's slowest statements, from its pg_stat_statements extension.

The extension may be missing: a server of the operator's own, or one started without it.
Everything else runs on, and `overview` says what is missing.
"""

import re
from datetime import datetime

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.default_settings import STATEMENTS_COUNTED_SINCE
from app.core.exceptions import StatementStatsUnavailableException
from app.core.statement_text import shown_statement
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.setting_crud import SettingCRUD
from app.crud.statement_stats_crud import (
    CountedStatement,
    StatementStatsCRUD,
    StatementSupport,
)
from app.models.enum_model import SettingCategory, StatementSort, StatementStatsState
from app.schemas.statement_stats_schema import StatementFigures, StatementStats
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.statement_stats")

SHOWN = 20
# The first with pg_stat_statements_info (PostgreSQL 14).
_OLDEST_VERSION = (1, 9)
# What the database gives for the text of a statement its reader may not read.
_WITHHELD = "<insufficient privilege>"
_ANOTHER_ROLES = "(another role's statement)"
# PostgreSQL drops the texts, and keeps the figures, when their file outgrows it.
_NO_TEXT = "(text not kept)"


def _text(query: str | None) -> str:
    if query is None:
        return _NO_TEXT
    return _ANOTHER_ROLES if query == _WITHHELD else shown_statement(query)


def _state(support: StatementSupport) -> StatementStatsState:
    if not support.loaded:
        return StatementStatsState.NOT_LOADED
    if support.version is None:
        return StatementStatsState.NOT_CREATED
    if tuple(map(int, re.findall(r"\d+", support.version))) < _OLDEST_VERSION:
        return StatementStatsState.OUTDATED
    return StatementStatsState.READY


def _figures(row: CountedStatement) -> StatementFigures:
    return StatementFigures(
        statement=_text(row.query),
        calls=row.calls,
        total_ms=row.total_ms,
        mean_ms=row.total_ms / row.calls,
        rows=row.rows,
    )


async def _since(
    db: AsyncSession, support: StatementSupport, counted: datetime
) -> datetime:
    """Since when this database's figures count: the last of the server's own start, the
    database being made, and the last time they were started afresh here (the server notes
    that one only when it leaves it no figures at all)."""
    known = [counted]
    if support.may_read_files:
        made = await StatementStatsCRUD.database_made_at(db)
        known += [made] if made else []
    row = await SettingCRUD.get_by_key(db, STATEMENTS_COUNTED_SINCE)
    if row is not None:
        known.append(datetime.fromisoformat(row.typed_value))
    return max(known)


class StatementStatsCoreService:
    """What the database's statements cost it."""

    @staticmethod
    @spanned()
    async def overview(
        db: AsyncSession, sort: StatementSort, limit: int = SHOWN
    ) -> StatementStats:
        """The slowest statements, or what the database lacks to say."""
        support = await StatementStatsCRUD.support(db)
        state = _state(support)
        created = support.version is not None
        if state is not StatementStatsState.READY:
            return StatementStats(state=state, created=created)
        try:
            async with db.begin_nested():
                rows = await StatementStatsCRUD.slowest(db, support, sort, limit)
                counted = await StatementStatsCRUD.counted_since(db, support)
                since = await _since(db, support, counted.reset_at)
        except DBAPIError as exc:
            record_exception_in_span(exc)
            logger.warning("Could not read the statement figures", exc_info=True)
            return StatementStats(state=StatementStatsState.REFUSED)
        return StatementStats(
            state=state,
            statements=[_figures(row) for row in rows],
            since=since,
            dropped=counted.dropped > 0,
            may_reset=support.may_reset,
            reads_all=support.reads_all,
        )

    @staticmethod
    @spanned()
    async def start_afresh(db: AsyncSession, username: str) -> None:
        """Drop this database's figures and count from now on.

        Raises:
            StatementStatsUnavailableException: there are none, or the server's role
                may not drop them.
        """
        support = await StatementStatsCRUD.support(db)
        state = _state(support)
        if state is StatementStatsState.NOT_LOADED:
            raise StatementStatsUnavailableException(
                "the database server does not load it (shared_preload_libraries)"
            )
        if state is not StatementStatsState.READY:
            raise StatementStatsUnavailableException(
                "its extension is missing or out of date in this database"
            )
        if not support.may_reset:
            raise StatementStatsUnavailableException(
                "LuxSwirl's database role may not reset it"
            )
        at = await StatementStatsCRUD.reset(db, support)
        await SettingCRUD.record(
            db,
            STATEMENTS_COUNTED_SINCE,
            at.isoformat(),
            category=SettingCategory.DATABASE,
            display_name="Statements counted since",
        )
        logger.info("Statement figures started afresh", extra={"username": username})
