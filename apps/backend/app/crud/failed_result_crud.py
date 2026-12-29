"""Failed result CRUD - failed results found by what they say, counted by check."""

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Row,
    SQLColumnExpression,
    Text,
    and_,
    any_,
    bindparam,
    case,
    cast,
    false,
    func,
    literal,
    null,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.synthetic_result import SYNTHETIC_ERROR_STARTS
from app.crud._like import contains_pattern
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckErrorType, CheckFailureKind

type FailedRow = Row[*tuple[object, ...]]


def _matching(
    since: datetime,
    until: datetime | None,
    *,
    check_ids: Sequence[UUID] | None,
    error_kind: CheckFailureKind | None,
    error_type: CheckErrorType | None,
    http_status: int | None,
) -> list[ColumnElement[bool]]:
    clauses = [CheckResult.success.is_(False), CheckResult.timestamp >= since]
    if until is not None:
        clauses.append(CheckResult.timestamp < until)
    if check_ids is not None:
        # One array, not one parameter an id: a statement takes 32,767.
        ids = cast(list(check_ids), ARRAY(PG_UUID(as_uuid=True)))
        clauses.append(CheckResult.check_id == any_(ids))
    if error_kind is not None:
        clauses.append(CheckResult.error_kind == error_kind)
    if error_type is not None:
        clauses.append(CheckResult.error_type == error_type)
    if http_status is not None:
        clauses.append(CheckResult.http_status_code == http_status)
    return clauses


def _noted[T](key: str, read: ColumnElement[T]) -> ColumnElement[T | None]:
    """`read`, of a result's metrics as JSON, for one whose metrics name `key`: few do,
    and only those are parsed. None for metrics that are no JSON the database reads."""
    return case(
        (
            and_(
                CheckResult.metrics.contains(f'"{key}"', autoescape=True),
                func.pg_input_is_valid(CheckResult.metrics, "jsonb"),
            ),
            read,
        ),
        else_=null(),
    )


class FailedResultCRUD:
    """Counts failed results by check, or by what a viewer's reading of them needs."""

    @staticmethod
    async def count_by_check(
        db: AsyncSession,
        since: datetime,
        until: datetime | None,
        *,
        error_contains: str | None = None,
        check_ids: Sequence[UUID] | None = None,
        error_kind: CheckFailureKind | None = None,
        error_type: CheckErrorType | None = None,
        http_status: int | None = None,
    ) -> list[FailedRow]:
        """Each check's failed results from `since` to `until` that match: check_id,
        results, first_at and last_at."""
        clauses = _matching(
            since,
            until,
            check_ids=check_ids,
            error_kind=error_kind,
            error_type=error_type,
            http_status=http_status,
        )
        if error_contains:
            clauses.append(
                CheckResult.error.ilike(contains_pattern(error_contains), escape="\\")
            )
        result = await db.execute(
            select(
                CheckResult.check_id,
                func.count().label("results"),
                func.min(CheckResult.timestamp).label("first_at"),
                func.max(CheckResult.timestamp).label("last_at"),
            )
            .where(*clauses)
            .group_by(CheckResult.check_id)
        )
        return list(result.all())

    @staticmethod
    async def count_by_error(
        db: AsyncSession,
        since: datetime,
        until: datetime | None,
        *,
        limit: int,
        named: Sequence[CheckFailureKind],
        check_ids: Sequence[UUID] | None = None,
        error_kind: CheckFailureKind | None = None,
        error_type: CheckErrorType | None = None,
        http_status: int | None = None,
    ) -> list[FailedRow]:
        """`count_by_check`, each check's results apart by all that `masked_error` judges
        an error by, so that one reading serves every result of a row: its kind, and,
        unless that is one of `named` and the run was no script's, its text, whether it
        is read as a synthetic run's with the type its metrics give, whether they are the
        size note, and their nameserver. The `limit` rows that failed last."""
        metrics = cast(CheckResult.metrics, JSONB)
        unreadable = and_(
            CheckResult.metrics.contains('"synthetic"', autoescape=True),
            func.pg_input_is_valid(CheckResult.metrics, "jsonb").is_(False),
        )
        scripted = or_(
            Check.ran_synthetic,
            func.coalesce(_noted("synthetic", metrics.has_key("synthetic")), false()),
            func.coalesce(unreadable, false()),
            func.coalesce(
                CheckResult.error.op("^@")(
                    any_(
                        bindparam(
                            "starts", list(SYNTHETIC_ERROR_STARTS), type_=ARRAY(Text)
                        )
                    )
                ),
                false(),
            ),
        )
        kind = cast(CheckResult.error_kind, Text)
        # The kind alone says what is shown: of a script's run, only this one kind.
        by_kind = or_(
            kind == literal(CheckFailureKind.AGENT_NO_PROCESS.value),
            and_(kind.in_([each.value for each in named]), scripted.is_(False)),
        )

        def told[T](value: SQLColumnExpression[T]) -> ColumnElement[T | None]:
            return case((func.coalesce(by_kind, false()), null()), else_=value)

        read = (
            select(
                CheckResult.check_id,
                CheckResult.timestamp,
                kind.label("kind"),
                CheckResult.error.is_not(None).label("has_error"),
                told(CheckResult.error).label("error"),
                told(scripted).label("scripted"),
                told(
                    _noted("synthetic", metrics["synthetic"]["error_type"].astext)
                ).label("script_error_type"),
                told(
                    _noted(
                        "metrics_truncated",
                        metrics["metrics_truncated"].astext == literal("true"),
                    )
                ).label("size_noted"),
                told(_noted("nameserver", metrics["dns"]["nameserver"].astext)).label(
                    "nameserver"
                ),
            )
            .join(Check, Check.id == CheckResult.check_id)
            .where(
                *_matching(
                    since,
                    until,
                    check_ids=check_ids,
                    error_kind=error_kind,
                    error_type=error_type,
                    http_status=http_status,
                )
            )
            .subquery("read")
        )
        alike = [column for column in read.c if column.name != "timestamp"]
        last_at = func.max(read.c.timestamp).label("last_at")
        result = await db.execute(
            select(
                *alike,
                func.count().label("results"),
                func.min(read.c.timestamp).label("first_at"),
                last_at,
            )
            .group_by(*alike)
            .order_by(last_at.desc())
            .limit(limit)
        )
        return list(result.all())
