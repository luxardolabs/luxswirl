"""An alert that mails to a real SMTP server on a local port: results reported,
decided and delivered as in production, each message read back from its bytes."""

from __future__ import annotations

import email
import email.policy
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from email.message import EmailMessage
from typing import Any

from app.core.datetime_utils import utc_now
from app.schemas.check_result_schema import AgentReportRequest, CheckResultCreate
from app.services.core.check_result_core_service import CheckResultCoreService
from app.services.core.silence_alert_core_service import SilenceAlertCoreService
from fixtures.alert_scene import Scene, make_scene
from fixtures.mail import MailServer, listening
from fixtures.outbox import deliver_in
from sqlalchemy.ext.asyncio import AsyncSession

TARGET = "https://api.example.com/health/tok3n-in-the-path"
NAME = "Production API"
# White on each of these, as the header of the HTML is.
GREEN, RED, AMBER, GREY = "#10b981", "#ef4444", "#b45309", "#4b5563"


def read(raw: str) -> EmailMessage:
    """A message as a mail reader has it, from its bytes, which are ASCII."""
    text = raw.removesuffix(".\r\n").replace("\r\n..", "\r\n.")
    message = email.message_from_bytes(
        text.encode("ascii"), policy=email.policy.default
    )
    assert isinstance(message, EmailMessage)
    return message


def body(message: EmailMessage, kind: str) -> str:
    part = message.get_body((kind,))
    assert part is not None
    content: str = part.get_content()
    return content


class Inbox:
    """A scene whose provider mails to a server of its own."""

    def __init__(self, scene: Scene, server: MailServer) -> None:
        self.scene = scene
        self.server = server
        self.start = utc_now() - timedelta(minutes=20)

    async def store(self, minute: int, ok: bool, **result: Any) -> None:
        """A result reported `minute` minutes in, stored and nothing decided."""
        check = self.scene.check
        answer = await CheckResultCoreService.process_agent_report(
            self.scene.db,
            AgentReportRequest(
                agent_id=self.scene.agents[0].id,
                checks=[
                    CheckResultCreate(
                        timestamp=self.start + timedelta(minutes=minute),
                        success=ok,
                        check_id=str(check.id),
                        display_name=check.display_name,
                        check_type=check.check_type,
                        target=check.target,
                        **result,
                    )
                ],
            ),
            verified_key_hash=None,
        )
        assert answer["results_processed"] == 1, answer

    async def report(self, minute: int, ok: bool, **result: Any) -> None:
        """`store`, then decided and mailed."""
        await self.store(minute, ok, **result)
        await deliver_in(self.scene.db)

    async def silence_pass(self) -> None:
        await SilenceAlertCoreService.evaluate(self.scene.db)
        await deliver_in(self.scene.db)

    @property
    def messages(self) -> list[EmailMessage]:
        return [read(raw) for raw in self.server.messages]

    @property
    def subjects(self) -> list[str]:
        return [str(message["Subject"]) for message in self.messages]


@asynccontextmanager
async def inbox(
    db: AsyncSession,
    trigger: str,
    config: dict[str, Any],
    *,
    provider: dict[str, Any] | None = None,
    alert: dict[str, Any] | None = None,
    **check: Any,
) -> AsyncIterator[Inbox]:
    scene = await make_scene(
        db,
        alert={
            "trigger_type": trigger,
            "trigger_config": config,
            "notify_on_recovery": True,
            **(alert or {}),
        },
        **{"display_name": NAME, "check_type": "http", "target": TARGET, **check},
    )
    server = MailServer()
    async with listening(server) as port:
        scene.provider.provider_type = "email"
        scene.provider.config = {
            "hostname": "127.0.0.1",
            "port": port,
            "security": "none",
            "from_email": "from@example.test",
            "to_email": "team@example.test",
            **(provider or {}),
        }
        await db.flush()
        yield Inbox(scene, server)


def certificate(days: int | None) -> dict[str, Any]:
    """The metrics of a certificate with `days` left, or one no rule reads."""
    # Half a day over, so that the days left are whole.
    ends = utc_now() + timedelta(days=days or 0, hours=12)
    text = "next spring" if days is None else ends.strftime("%b %d %H:%M:%S %Y GMT")
    return {"response": {"ssl_certificate": {"expiration_date": text}}}


def header(message: EmailMessage) -> tuple[str, str]:
    """The HTML header's colour and text."""
    html = body(message, "html")
    colour = html.split(".header { background: ")[1].split(";")[0]
    heading = html.split('<h2 style="margin: 0;">')[1].split("</h2>")[0]
    return colour, re.sub("<[^>]+>", "", heading)


STATUS = {"on_status": ["error"], "consecutive_failures": 1}
OVER = {"metric": "latency_ms", "operator": ">", "value": 1000}


