"""An alert episode survives a parent's outage over it, the log's retention,
and a threshold key stored before keys named no value.

The purge keeps each alert's newest row for a check that is the check's own
state, so a parent's outage over a long outage neither repeats its
announcement nor loses its recovery; an SSL alert reads past a parent's outage
as every other alert does; a breach stored under an over-long key, as its
SHA-256, is still the breach it recorded."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from app.core.datetime_utils import utc_now
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.base import NotificationContext
from app.services.core.alert_evaluation_core_service import AlertEvaluationCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_check_mapping,
    make_alert_notification_mapping,
    make_check,
    make_check_result,
    make_notification_provider,
)
from fixtures.outbox import deliver_in
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

THRESHOLD = {
    "trigger_type": "threshold",
    "trigger_config": {"metric": "latency_ms", "operator": ">", "value": 100},
}
Run = tuple[int, bool, float | None]
DOWN: Run = (0, False, 10.0)
UP: Run = (0, True, 10.0)


@pytest.fixture
def sent() -> Iterator[list[NotificationContext]]:
    contexts: list[NotificationContext] = []

    async def _send(self: Any, context: NotificationContext) -> bool:
        contexts.append(context)
        return True

    with patch(
        "app.notifications.providers.webhook.WebhookNotificationProvider.send", _send
    ):
        yield contexts


class Scene:
    def __init__(
        self, db: AsyncSession, agents: list[Any], check: Any, alert: Any
    ) -> None:
        self.db = db
        self.agents = agents
        self.check = check
        self.alert = alert
        self.at = utc_now() - timedelta(hours=1)

    async def run(self, *runs: Run, parent_ok: bool | None = None) -> None:
        for who, success, latency in runs:
            self.at += timedelta(seconds=30)
            if parent_ok is not None:
                self.db.add(
                    make_check_result(
                        check_id=self.check.depends_on_check_id,
                        agent_id=self.agents[0].id,
                        success=parent_ok,
                        timestamp=self.at - timedelta(seconds=1),
                    )
                )
            result = make_check_result(
                check_id=self.check.id,
                agent_id=self.agents[who].id,
                success=success,
                latency_ms=latency,
                timestamp=self.at,
            )
            self.db.add(result)
            await self.db.flush()
            await AlertEvaluationCoreService.evaluate_check_result(self.db, result)
            await deliver_in(self.db)


async def _scene(db: AsyncSession, *, with_parent: bool = False, **alert: Any) -> Scene:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    parent = None
    if with_parent:
        parent = make_check(agent_id=agent.id)
        db.add(parent)
        await db.flush()
    check = make_check(
        agent_id=agent.id, depends_on_check_id=parent.id if parent else None
    )
    alert_row = make_alert(**{"resend_interval_minutes": None, **alert})
    provider = make_notification_provider()
    db.add_all([check, alert_row, provider])
    await db.flush()
    db.add_all(
        [
            make_alert_check_mapping(alert_id=alert_row.id, check_id=check.id),
            make_alert_notification_mapping(
                alert_id=alert_row.id, notification_provider_id=provider.id
            ),
        ]
    )
    await db.flush()
    return Scene(db, [agent], check, alert_row)


def told(sent: list[NotificationContext]) -> list[str]:
    return ["up" if c.is_recovery else "down" for c in sent]


async def _age_all(db: AsyncSession, alert_id: Any, days: int) -> None:
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.alert_id == alert_id)
        .values(sent_at=utc_now() - timedelta(days=days))
    )


async def _purge(db: AsyncSession) -> int:
    return await NotificationLogCRUD.delete_older_than(
        db, utc_now() - timedelta(days=30)
    )


# --- control -----------------------------------------------------------------


async def test_control_an_outage_longer_than_retention_still_ends(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    scene = await _scene(db)
    await scene.run(DOWN)
    await _age_all(db, scene.alert.id, 40)
    await _purge(db)
    await scene.run(UP)

    assert told(sent) == ["down", "up"]


# --- the purge keeps the check's own last state ------------------------------


async def test_purge_keeps_parent_down_and_drops_the_announced_outage(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """The leaf's outage was announced 40 days ago and it is still down; its
    parent went down since (a parent_down row, the alert's newest for the
    check). The purge keeps only that row; every reader that decides the
    leaf's outage skips it, so the parent's recovery re-announces the outage."""
    scene = await _scene(db, with_parent=True)
    await scene.run(DOWN, parent_ok=True)
    await _age_all(db, scene.alert.id, 40)
    await scene.run(DOWN, parent_ok=False)
    await _purge(db)
    await scene.run(DOWN, parent_ok=True)
    await scene.run(UP, parent_ok=True)

    assert told(sent) == ["down", "up"]


async def test_purge_keeps_parent_down_and_drops_the_announced_breach_recovery(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """Same, the parent's outage over and the leaf recovering under it too:
    the recovery is never told, the outage announced 40 days ago stays open."""
    scene = await _scene(db, with_parent=True)
    await scene.run(DOWN, parent_ok=True)
    await _age_all(db, scene.alert.id, 40)
    await scene.run(DOWN, parent_ok=False)
    await _purge(db)
    await scene.run(UP, parent_ok=False)

    assert told(sent) == ["down", "up"]


# --- a threshold key stored as its SHA-256 ----------------------------------


async def test_a_breach_stored_under_a_hashed_key_is_not_announced_again(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """A threshold of many digits made a key longer than the column, stored as
    its SHA-256 (`_fit_state_key`) before keys named no value. After the
    upgrade the same breach goes on: it is not announced again."""
    huge = 10**45
    scene = await _scene(
        db,
        trigger_type="threshold",
        trigger_config={"metric": "latency_ms", "operator": "<", "value": huge},
    )
    await scene.run((0, True, 500.0))
    legacy = AlertEvaluationCoreService._fit_state_key(f"threshold:latency_ms:<:{huge}")
    assert not legacy.startswith("threshold:")
    await db.execute(
        update(NotificationLog)
        .where(NotificationLog.alert_id == scene.alert.id)
        .values(notification_hash=legacy)
    )
    await scene.run((0, True, 500.0), (0, True, 400.0))

    assert told(sent) == ["down"]


# --- SSL reads past a parent's outage -----------------------------------------


async def test_ssl_renewal_after_a_parent_outage_is_told(
    db: AsyncSession, sent: list[NotificationContext]
) -> None:
    """The certificate's band was announced; the parent went down while it
    was still in band (a parent_down row); the parent recovers and the
    certificate is renewed. The renewal is never told: the SSL gate reads the
    alert's last row without skipping parent_down, unlike every other reader
    the change moved."""
    scene = await _scene(
        db,
        with_parent=True,
        notify_on_recovery=True,
        trigger_type="ssl_cert_expiry",
        trigger_config={"days_thresholds": [30]},
    )

    async def ssl(days: int, parent_ok: bool) -> None:
        scene.at += timedelta(seconds=30)
        scene.db.add(
            make_check_result(
                check_id=scene.check.depends_on_check_id,
                agent_id=scene.agents[0].id,
                success=parent_ok,
                timestamp=scene.at - timedelta(seconds=1),
            )
        )
        result = make_check_result(
            check_id=scene.check.id,
            agent_id=scene.agents[0].id,
            success=True,
            timestamp=scene.at,
            metrics=json.dumps(
                {"response": {"ssl_certificate": {"days_until_expiration": days}}}
            ),
        )
        scene.db.add(result)
        await scene.db.flush()
        await AlertEvaluationCoreService.evaluate_check_result(scene.db, result)
        await deliver_in(scene.db)

    await ssl(10, parent_ok=True)
    await ssl(10, parent_ok=False)
    await ssl(90, parent_ok=True)

    assert told(sent) == ["down", "up"]
