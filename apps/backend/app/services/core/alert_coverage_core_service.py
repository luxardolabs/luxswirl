"""
Alert coverage - which checks an alert covers, decided when it is asked.

A non-global alert covers the checks it is mapped to. A global one covers every
check, whenever and however either was made, that matches its `check_filters`
(all when it has none), except one it is switched off for. Nothing is written
when a check or an alert is made, so no path that makes one can leave a check
unwatched, and a check's tags, type, name or agent are read as they are now.

Every reader asks here: queueing and deciding a result, the silence pass, a
delivery, and what the API and the check form show.
"""

import fnmatch
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.crud.alert_coverage_crud import AlertCoverageCRUD, CheckFacts, mapped_pairs
from app.crud.alert_crud import AlertCRUD
from app.models.alert_check_mapping_model import AlertCheckMapping
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.schemas.alert_trigger_config_schema import CheckFilters
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.alert_coverage")


class _Filterable(Protocol):
    """What a filter reads: a check row, or its `CheckFacts`."""

    @property
    def agent_id(self) -> UUID: ...
    @property
    def check_type(self) -> str: ...
    @property
    def display_name(self) -> str: ...
    @property
    def tags(self) -> list[str] | None: ...


class _Covered(_Filterable, Protocol):
    """A check an alert covers or not."""

    @property
    def id(self) -> UUID: ...


class AlertCoverageCoreService:
    """Decides which checks an alert covers."""

    @staticmethod
    def filters(trigger_config: dict[str, Any] | None) -> CheckFilters | None:
        """A global alert's check filters, or None when it has none.

        Filters that cannot be read are none, with a warning: an alert that
        watches too much is noticed, one that watches nothing is not.
        """
        stored = (trigger_config or {}).get("check_filters")
        if not stored:
            return None
        try:
            return CheckFilters.model_validate(stored)
        except ValidationError:
            logger.warning("An alert's check_filters cannot be read; it covers all")
            return None

    @staticmethod
    def matches(filters: CheckFilters | None, check: _Filterable) -> bool:
        """Whether the check matches every filter given. An empty one is not
        given: a check of any agent, of any type, of any name (`*` and `?` are
        wildcards), with every tag named and none of the excluded ones."""
        if filters is None:
            return True
        if filters.agent_ids and check.agent_id not in filters.agent_ids:
            return False
        if filters.check_types and check.check_type not in filters.check_types:
            return False
        if filters.check_names and not any(
            fnmatch.fnmatchcase(check.display_name, pattern)
            for pattern in filters.check_names
        ):
            return False
        tags = set(check.tags or ())
        return set(filters.tags or ()) <= tags and tags.isdisjoint(
            filters.exclude_tags or ()
        )

    @staticmethod
    @spanned()
    async def alerts_on_check(
        db: AsyncSession, check: Check
    ) -> list[tuple[Alert, datetime | None]]:
        """The enabled alerts that cover the check, each with when its pair was
        held (`AlertHold`), None when it is not."""
        return [
            (alert, held_since)
            for alert, held_since in await AlertCoverageCRUD.enabled_alerts_on_check(
                db, check.id
            )
            if not alert.is_global
            or AlertCoverageCoreService.matches(
                AlertCoverageCoreService.filters(alert.trigger_config), check
            )
        ]

    @staticmethod
    @spanned()
    async def checks_with_result_alerts(
        db: AsyncSession, check_ids: Collection[UUID]
    ) -> set[UUID]:
        """Which of `check_ids` an enabled alert evaluates results for (any
        trigger but the silence ones, which fire on missing results). At most
        four statements, however many checks."""
        covered = await AlertCoverageCRUD.checks_with_own_result_alerts(db, check_ids)
        rest = set(check_ids) - covered
        alerts = await AlertCoverageCRUD.global_result_alerts(db) if rest else []
        if not alerts:
            return covered
        off = await AlertCoverageCRUD.switched_off_pairs(
            db, [alert_id for alert_id, _ in alerts], rest
        )
        filters = {
            alert_id: AlertCoverageCoreService.filters(config)
            for alert_id, config in alerts
        }
        facts: dict[UUID, CheckFacts] = {}
        if any(filters.values()):
            facts = {
                fact.id: fact for fact in await AlertCoverageCRUD.check_facts(db, rest)
            }
        for alert_id, wanted in filters.items():
            covered |= {
                check_id
                for check_id in rest
                if (alert_id, check_id) not in off
                and (
                    wanted is None
                    or (
                        check_id in facts
                        and AlertCoverageCoreService.matches(wanted, facts[check_id])
                    )
                )
            }
        return covered

    @staticmethod
    def pairs_among(
        alert: Alert, checks: Iterable[_Covered]
    ) -> dict[UUID, AlertCheckMapping | None]:
        """Which of `checks` the alert covers, by id, each with its pair's row
        when it has one. The alert's mappings are loaded."""
        mapped = mapped_pairs(alert.check_mappings)
        filters = (
            AlertCoverageCoreService.filters(alert.trigger_config)
            if alert.is_global
            else None
        )
        pairs: dict[UUID, AlertCheckMapping | None] = {}
        for check in checks:
            mapping = mapped.get(check.id)
            on = mapping.is_enabled if mapping else alert.is_global
            if on and AlertCoverageCoreService.matches(filters, check):
                pairs[check.id] = mapping
        return pairs

    @staticmethod
    def left_out_by_tag(alert: Alert, checks: Iterable[_Covered]) -> set[UUID]:
        """Which of `checks` the alert would reach but for its own `exclude_tags`."""
        filters = (
            AlertCoverageCoreService.filters(alert.trigger_config)
            if alert.is_global
            else None
        )
        if filters is None or not filters.exclude_tags:
            return set()
        reaches = filters.model_copy(update={"exclude_tags": None})
        return {
            check.id
            for check in checks
            if AlertCoverageCoreService.matches(reaches, check)
            and not AlertCoverageCoreService.matches(filters, check)
        }

    @staticmethod
    @spanned(ids=("check_id",))
    async def covers(db: AsyncSession, alert: Alert, check_id: UUID) -> bool:
        """Whether the alert covers the check now, enabled or not: the pair not
        switched off, and the check one it reaches."""
        mapping = await AlertCRUD.get_check_mapping(db, alert.id, check_id)
        if mapping is not None and not mapping.is_enabled:
            return False
        if not alert.is_global:
            return mapping is not None
        filters = AlertCoverageCoreService.filters(alert.trigger_config)
        facts = await AlertCoverageCRUD.check_facts(db, [check_id])
        return any(AlertCoverageCoreService.matches(filters, fact) for fact in facts)

    @staticmethod
    @spanned()
    async def covered_by_global(
        db: AsyncSession, alerts: Sequence[Alert]
    ) -> dict[UUID, list[UUID]]:
        """The checks each global alert of `alerts` covers, in id order. Two
        statements, however many alerts."""
        scoped = {
            alert.id: AlertCoverageCoreService.filters(alert.trigger_config)
            for alert in alerts
            if alert.is_global
        }
        if not scoped:
            return {}
        facts = await AlertCoverageCRUD.check_facts(db)
        off = await AlertCoverageCRUD.switched_off_pairs(db, list(scoped))
        return {
            alert_id: [
                fact.id
                for fact in facts
                if (alert_id, fact.id) not in off
                and AlertCoverageCoreService.matches(filters, fact)
            ]
            for alert_id, filters in scoped.items()
        }

    @staticmethod
    @spanned(ids=("check_id",))
    async def alert_ids_on_check(db: AsyncSession, check_id: UUID) -> set[UUID]:
        """The alerts ticked for a check: those mapped to it, and every global
        one not switched off for it. A global alert whose filters leave the
        check out is still ticked: ticking is the pair's own switch, and the
        filters narrow it."""
        mapped = {
            mapping.alert_id: mapping
            for mapping in await AlertCRUD.list_check_mappings(db, check_id)
        }
        global_ids = await AlertCoverageCRUD.list_global_alert_ids(db)
        off = {
            alert_id
            for alert_id in global_ids
            if alert_id in mapped and not mapped[alert_id].is_enabled
        }
        return (set(mapped) | global_ids) - off
