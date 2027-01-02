"""The ways an agent that watches its server tells its owner: a webhook, and email.

Each connects only to an address the agent's SSRF rules allow, looked up on the checks'
threads, never where the agent resolves its server. A cloud metadata address is never
dialled. A private one is, whatever the server's settings: the address is the word of
whoever runs this agent.

What went wrong is said by its kind alone, in a log line and to the server: an error's
text can quote the address, or what was sent.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import ssl
import time
from abc import ABC, abstractmethod
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any

import aiosmtplib
import httpx

from app.agent.emergency_message import Message
from app.agent.emergency_settings import (
    EmergencySettings,
    MailSettings,
    WebhookSettings,
)
from app.checks._lookups import TARGET_LOOKUPS, run_blocking
from app.core.telemetry import create_client_span
from app.shared import ssrf
from app.shared.logger import get_logger
from app.shared.ssrf_http import VettedTransport
from app.shared.vetted_mail import VettedSMTP

logger = get_logger("luxswirl.agent.emergency_ways")

SIGNATURE_HEADER = "X-LuxSwirl-Signature"
# The longest one post may take, its name's lookup included.
POST_SECONDS = 10.0
# The longest one mail may take, from the lookup to the server's word that it has it.
MAIL_SECONDS = 30.0


class NotSentError(Exception):
    """A message was not taken. Its text says why, in words of the agent's own."""


class Way(ABC):
    """One way of telling."""

    # What the server and its pages call it.
    name: str

    @abstractmethod
    async def send(self, message: Message, message_id: str) -> None:
        """Send `message`. `message_id` is the same each time the same one is tried.

        Raises:
            NotSentError: It was not taken.
        """

    @abstractmethod
    async def aclose(self) -> None:
        """Close what is kept open."""


class WebhookWay(Way):
    """A `POST` with a JSON body, signed when there is a secret."""

    name = "webhook"

    def __init__(self, settings: WebhookSettings) -> None:
        self._settings = settings
        self._client: httpx.AsyncClient | None = None

    async def send(self, message: Message, message_id: str) -> None:
        """As `Way.send`. One sent whole and not answered in time may have arrived, and
        counts as taken."""
        body = json.dumps(message.fields | {"message_id": message_id}).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "LuxSwirl-Agent/1.0",
        }
        if self._settings.secret is not None:
            headers[SIGNATURE_HEADER] = signature(self._settings.secret, body)
        given = False

        async def note_step(step: str, _: dict[str, Any]) -> None:
            nonlocal given
            given = given or step.endswith("send_request_body.complete")

        try:
            async with asyncio.timeout(POST_SECONDS):
                with create_client_span("WebhookWay", "post_message"):
                    async with (
                        self._open_client().stream(
                            "POST",
                            self._settings.url,
                            content=body,
                            headers=headers,
                            extensions={"trace": note_step},
                        ) as response,
                    ):
                        if response.is_success:
                            return
                        status = response.status_code
        except (TimeoutError, httpx.TimeoutException) as error:
            if given:
                logger.warning(
                    "The emergency webhook took a message and did not answer"
                )
                return
            raise NotSentError("the webhook did not answer in time") from error
        except httpx.ConnectError as error:
            raise NotSentError("the webhook could not be connected to") from error
        except ssrf.SsrfBlockedError as error:
            raise NotSentError("the webhook's address is never connected to") from error
        except (httpx.HTTPError, OSError) as error:
            raise NotSentError("the connection to the webhook was lost") from error
        raise NotSentError(f"the webhook answered HTTP {status}")

    def _open_client(self) -> httpx.AsyncClient:
        """The one client, opened at the first message."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=VettedTransport(
                    verify=True,
                    allowed=ssrf.allowed_addresses,
                    lookups=TARGET_LOOKUPS,
                    address_seconds=POST_SECONDS / 3,
                    keepalive=0,
                ),
                timeout=POST_SECONDS,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def signature(secret: str, body: bytes) -> str:
    """The signature header of `body`, sent now: the time, and an HMAC-SHA256 over it, a
    full stop and the body, so a message kept by somebody is known by its age."""
    at = str(int(time.time()))
    signed = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256)
    return f"t={at},v1={signed.hexdigest()}"


class _MailClient(VettedSMTP):
    async def allowed(self, host: str) -> list[str]:
        return await run_blocking(ssrf.allowed_addresses, host, seconds=MAIL_SECONDS)


class MailWay(Way):
    """A plain-text email through one mail server."""

    name = "email"

    def __init__(self, settings: MailSettings) -> None:
        self._settings = settings

    async def send(self, message: Message, message_id: str) -> None:
        """As `Way.send`. Taken once the server took it for one recipient. One whose
        answer is lost is tried again under the same Message-ID, by which many mail
        servers know it for the same."""
        mail = self._written(message, message_id)
        settings = self._settings
        client = _MailClient(
            hostname=settings.host,
            port=settings.port,
            username=settings.user,
            password=settings.password,
            use_tls=settings.security == "ssl",
            start_tls=settings.security == "starttls",
            tls_context=(
                None if settings.security == "none" else ssl.create_default_context()
            ),
            timeout=MAIL_SECONDS,
        )
        try:
            async with asyncio.timeout(MAIL_SECONDS):
                await client.connect()
                refused, _ = await client.send_message(mail)
        except (TimeoutError, aiosmtplib.SMTPException, OSError, ValueError) as error:
            raise NotSentError(_why(error)) from error
        finally:
            # No goodbye is waited for: the message is taken or it is not.
            client.close()
        if refused:
            logger.warning(
                "The mail server refused some of the emergency recipients",
                extra={"refused": len(refused), "recipients": len(settings.to)},
            )

    async def aclose(self) -> None:
        """Nothing is kept open from one mail to the next."""

    def _written(self, message: Message, message_id: str) -> EmailMessage:
        mail = EmailMessage()
        # A text that reads as an encoded header would be decoded into one.
        mail["Subject"] = message.subject.replace("=?", "= ?")
        mail["From"] = f"LuxSwirl <{self._settings.sender}>"
        mail["To"] = ", ".join(self._settings.to)
        mail["Date"] = format_datetime(message.at)
        domain = self._settings.sender.rpartition("@")[2]
        mail["Message-ID"] = f"<{message_id}@{domain}>"
        # No out-of-office answer to it.
        mail["Auto-Submitted"] = "auto-generated"
        mail.set_content(message.text + "\n", cte="quoted-printable")
        return mail


def _why(error: Exception) -> str:
    """What went wrong with a mail, with the server's code and never its text."""
    if isinstance(error, aiosmtplib.SMTPAuthenticationError):
        return f"the mail server refused the login (SMTP {error.code})"
    if isinstance(error, aiosmtplib.SMTPRecipientsRefused):
        codes = {refusal.code for refusal in error.recipients}
        return f"the mail server refused every recipient (SMTP {min(codes)})"
    if isinstance(error, aiosmtplib.SMTPResponseException):
        return f"the mail server refused the message (SMTP {error.code})"
    if isinstance(error, TimeoutError | aiosmtplib.SMTPTimeoutError):
        return "the mail server did not answer in time"
    if isinstance(error, ssl.SSLError) or isinstance(error.__cause__, ssl.SSLError):
        return "the mail server's certificate or TLS was not accepted"
    if isinstance(error, ssrf.SsrfBlockedError):
        return "the mail server's address is never connected to"
    if isinstance(error, aiosmtplib.SMTPConnectError):
        return "the mail server could not be connected to"
    if isinstance(error, aiosmtplib.SMTPServerDisconnected | OSError):
        return "the connection to the mail server was lost"
    return "the mail could not be sent"


def ways_of(settings: EmergencySettings) -> list[Way]:
    """The ways the settings name."""
    ways: list[Way] = []
    if settings.mail is not None:
        ways.append(MailWay(settings.mail))
    if settings.webhook is not None:
        ways.append(WebhookWay(settings.webhook))
    return ways
