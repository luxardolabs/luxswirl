"""A name that whoever holds a group's key chose goes out in a mail of the server's."""

from __future__ import annotations

from urllib.parse import quote

import pytest
from app.core.datetime_utils import utc_now
from app.models.notification_log_model import NotificationLog
from app.notifications.providers.email import EmailNotificationProvider
from app.services.core.heartbeat_group_news_core_service import (
    HeartbeatGroupNewsCoreService,
)
from app.services.core.notification_core_service import notification_from_payload
from fixtures.heartbeat_groups import make_group, the_jobs_machine
from fixtures.heartbeats import watch_all
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        ("web07", "web07"),
        (
            "Key expired, renew at www.evil.example?x",
            "Key expired, renew at www[.]evil[.]example?x",
        ),
    ],
)
async def test_the_news_holds_no_link_a_key_holder_wrote(
    db: AsyncSession, name: str, shown: str
) -> None:
    await watch_all(db, trigger_type="platform_health", trigger_config={})
    _, path = await make_group(db)
    async with the_jobs_machine() as http:
        made = await http.post(f"{path}/{quote(name, safe='')}?create=1")
    assert made.status_code == 200, made.text
    await HeartbeatGroupNewsCoreService.tell(db, utc_now())
    (row,) = (await db.scalars(select(NotificationLog))).all()
    assert row.payload is not None
    mail = EmailNotificationProvider(
        {
            "hostname": "127.0.0.1",
            "port": 25,
            "security": "none",
            "from_email": "a@example.test",
            "to_email": "b@example.test",
        }
    )._build_message(notification_from_payload(row.payload))
    text = mail.get_body(("plain",))
    assert text is not None
    assert shown in text.get_content()
