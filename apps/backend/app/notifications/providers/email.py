"""
Email (SMTP) Notification Provider.
"""

import asyncio
import logging
import re
import ssl
from email.header import Header
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import EmailPolicy
from email.utils import localtime
from types import TracebackType
from typing import Any, ClassVar, Literal
from uuid import UUID, uuid4

import aiosmtplib
from aiosmtplib.protocol import normalize_message_line_endings
from aiosmtplib.typing import Default, SMTPStatus

from app.core.job_output import without_links
from app.core.mail_address import read_addresses
from app.models.enum_model import AlertNews
from app.notifications.config_fields import require_fields
from app.notifications.email_templates import render_email
from app.notifications.news import LOOKS, PLATFORM_NEWS
from app.notifications.providers._vetted_mail import VettedSMTP
from app.notifications.providers.base import (
    TEST_NOTE,
    BaseNotificationProvider,
    Handover,
    NotificationContext,
)
from app.notifications.ready_mail import ReadyMail

# What a config that names no security gets: its password never crosses the network
# unencrypted unless `none` is said.
DEFAULT_SECURITY = "starttls"

# Who a message is from when its From address has no name.
DEFAULT_SENDER_NAME = "LuxSwirl"
# What stands over a job's own words.
JOB_SAID = "The end of what the job sent:"

_RECIPIENT_FIELDS = ("to_email", "cc", "bcc")

# How a body's lines are written: none longer than a mail server takes (RFC 5321,
# 4.5.3.1.6), whatever the text put in it.
_BODY_ENCODING = "quoted-printable"


class _Subject(str):
    """A subject written out as the text it is.

    The library reads a text it is given as a header already encoded, so a check
    named `=?utf-8?q?...?=` would come out as whatever that decodes to, a line
    break and another header included. This one is encoded whole unless it is a
    short line of plain ASCII with nothing in it that a reader would decode.
    """

    __slots__ = ()
    # What the library's policy knows a header it can write by.
    name: ClassVar[str] = "Subject"

    def fold(self, *, policy: EmailPolicy) -> str:
        """The header's lines, each word of it encoded on its own line."""
        text = str(self)
        plain = text.isascii() and text.isprintable() and "=?" not in text
        if not plain or len(f"{self.name}: {text}") > 78:
            text = Header(text, "utf-8", header_name=self.name).encode(
                linesep=policy.linesep
            )
        return f"{self.name}: {text}{policy.linesep}"


class RecipientsRefusedError(Exception):
    """The mail server refused some of a message's recipients and took it for the
    others. Its message is the app's own: how many, and the first refusal's
    code, never an address or the server's text."""

    def __init__(self, *, refused: int, recipients: int, code: int) -> None:
        super().__init__(f"{refused} of {recipients} recipients refused (SMTP {code})")


class _MailClient(VettedSMTP):
    """The SMTP client for one message, noting in `handover` when the message is
    handed over and what the server says of it. Nothing follows that answer: the
    goodbye is said and not waited for, so a server that falls silent then
    neither hides what it said nor holds the attempt."""

    handover: Handover

    async def data(
        self,
        message: str | bytes,
        /,
        *,
        timeout: float | Literal[Default.token] | None = Default.token,
    ) -> aiosmtplib.SMTPResponse:
        """The library's own, in its two steps: the server is asked for leave to
        send, and only what follows that is the message.

        Raises:
            SMTPDataError: The server refused, before the message or after it.
        """
        wait = self.timeout if isinstance(timeout, Default) else timeout
        leave = await self.execute_command(b"DATA", timeout=wait)
        if leave.code != SMTPStatus.start_input:
            raise aiosmtplib.SMTPDataError(leave.code, leave.message)
        if self.protocol is None:
            raise aiosmtplib.SMTPServerDisconnected("Connection lost")
        raw = message.encode("ascii") if isinstance(message, str) else message
        # A line that starts with a period has it doubled (RFC 5321, 4.5.2).
        body = re.sub(rb"(?m)^\.", b"..", normalize_message_line_endings(raw))
        self.protocol.write(body + b".\r\n")
        self.handover.given = True
        answer = await self.protocol.read_response(timeout=wait)
        # The first digit is the answer (RFC 5321, 4.2.1): 2 took it, 4 and 5
        # refused it, and anything else says neither.
        if 200 <= answer.code < 300:
            self.handover.taken = True
            return answer
        if 400 <= answer.code < 600:
            self.handover.taken = False
        raise aiosmtplib.SMTPDataError(answer.code, answer.message)

    async def rset(
        self, *, timeout: float | Literal[Default.token] | None = Default.token
    ) -> aiosmtplib.SMTPResponse:
        """Nothing: the library clears the envelope for the next message after a
        refusal, and there is none."""
        return aiosmtplib.SMTPResponse(SMTPStatus.completed, "")

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        lost = isinstance(exc, asyncio.CancelledError | ConnectionError | TimeoutError)
        if not lost and self.protocol is not None and self.protocol.is_connected:
            self.protocol.write(b"QUIT\r\n")
        self.close()


class EmailNotificationProvider(BaseNotificationProvider):
    """
    Email notification provider using SMTP.

    Supports various SMTP configurations including Gmail, Office365, and custom SMTP servers.
    """

    provider_type = "email"

    @property
    def logger(self) -> logging.Logger:
        """Get logger instance (lazy initialization to ensure proper configuration)."""
        return logging.getLogger("luxswirl.notifications.email")

    def validate_config(self, config: dict[str, Any]) -> None:
        """
        Validate email provider configuration.

        Required fields:
        - hostname: SMTP server hostname
        - port: SMTP server port
        - from_email: Sender email address
        - to_email: Recipient email address(es), separated by commas

        Optional fields:
        - username: SMTP authentication username
        - password: SMTP authentication password
        - security: "none", "starttls" (the default), or "ssl"
        - cc: CC recipients
        - bcc: BCC recipients
        - ignore_tls_error: Ignore TLS certificate errors
        - custom_subject: Custom subject template
        - custom_message: Custom plain-text body template (no form shows it)
        """
        require_fields(config, "hostname", "port", "from_email", "to_email")

    def network_targets(self) -> list[str]:
        """The mail server, which the SSRF settings judge when it is saved."""
        return [self.config["hostname"]]

    async def send(self, context: NotificationContext) -> bool:
        """
        Send email notification.

        Args:
            context: Notification context

        Returns:
            True if email was sent successfully

        Raises:
            CheckTargetBlockedError: The SSRF settings refuse every address of the
                mail server.
            Exception: If email fails to send
        """
        self.logger.debug(
            "Starting email send",
            extra={"to_email": self.config["to_email"]},
        )
        self.logger.debug(
            "SMTP config",
            extra={
                "smtp_hostname": self.config["hostname"],
                "smtp_port": self.config["port"],
                "security": self.config.get("security", DEFAULT_SECURITY),
            },
        )

        # Build email message
        msg = self._build_message(context)
        self.logger.debug(
            "Email message built",
            extra={"subject": msg["Subject"]},
        )

        # Send via async SMTP
        self.logger.debug("Initiating SMTP connection...")
        await self._send_smtp(msg)

        self.logger.info(
            "Email notification sent successfully",
            extra={"to_email": self.config["to_email"]},
        )
        return True

    async def send_ready(self, mail: ReadyMail) -> bool:
        """Send a mail that is written already, as `send` sends a notification.

        Raises:
            Exception: As `send` does.
        """
        await self._send_smtp(
            self._message(mail.id, mail.subject, mail.text, mail.html)
        )
        return True

    def _build_message(self, context: NotificationContext) -> EmailMessage:
        """
        Build the email message of a notification.

        Args:
            context: Notification context

        Returns:
            The message, its text and its HTML as alternatives
        """
        subject_template = context.custom_subject or self.config.get("custom_subject")
        subject = self.format_subject(context, subject_template)

        # Body - plain text
        text_template = context.custom_message or self.config.get("custom_message")
        text_body = self.format_message(context, text_template)
        if context.job_output:
            # Quoted, so that nothing in it reads as the server's own words.
            quoted = "\n".join(
                f"> {line}" for line in without_links(context.job_output).split("\n")
            )
            text_body = f"{text_body}\n\n{JOB_SAID}\n{quoted}"
        if context.is_test:
            subject = f"[TEST] {subject}"
            text_body = f"{TEST_NOTE}\n\n{text_body}"

        return self._message(
            context.notification_id or uuid4(),
            subject,
            text_body,
            self._build_html_body(context),
        )

    def _message(
        self, mail_id: UUID, subject: str, text: str, html: str
    ) -> EmailMessage:
        """The message to this provider's recipients: names and subject encoded where
        they need it, addresses never, and no line longer than a mail server takes."""
        msg = EmailMessage()
        sender = read_addresses(self.config["from_email"])[0][0]
        msg["From"] = (
            sender
            if sender.display_name.strip()
            else Address(DEFAULT_SENDER_NAME, sender.username, sender.domain)
        )
        msg["To"] = self._addresses("to_email")
        if cc := self._addresses("cc"):
            msg["Cc"] = cc
        # Read for the envelope, and taken off before the message is sent.
        if bcc := self._addresses("bcc"):
            msg["Bcc"] = bcc
        msg["Date"] = localtime()
        # The same at every attempt at one mail, so that a mail server or
        # reader can drop the second of one that arrived twice.
        domain = sender.domain if sender.domain.isascii() else "luxswirl"
        msg["Message-ID"] = f"<{mail_id}@{domain}>"

        # A header is one line: a break in the text put in it (an error's, a
        # target's) becomes a space.
        msg["Subject"] = _Subject(" ".join(subject.split()))

        # Attach both plain text and HTML
        msg.set_content(text, cte=_BODY_ENCODING)
        msg.add_alternative(html, subtype="html", cte=_BODY_ENCODING)

        return msg

    def _addresses(self, name: str) -> list[Address]:
        """The addresses the field `name` holds; none when it is left out."""
        return read_addresses(self.config.get(name, ""))[0]

    def _build_html_body(self, context: NotificationContext) -> str:
        """
        Build HTML email body with nice formatting.

        Args:
            context: Notification context

        Returns:
            HTML email body
        """
        look = context.look
        shown = LOOKS[AlertNews(context.shown_status)]
        latency = (
            f"{context.latency_ms:.2f}ms" if context.latency_ms is not None else "N/A"
        )
        return render_email(
            "check_status.html",
            status_color=look.colour,
            status_emoji=look.emoji,
            status_text=context.told,
            check_name=context.check_name,
            note=TEST_NOTE if context.is_test else None,
            # (label, value, colour or None)
            fields=[
                ("About", context.check_name, None),
                ("Status", f"{shown.emoji} {context.shown_status}", shown.colour),
                ("Timestamp", context.timestamp, None),
            ]
            if context.told in PLATFORM_NEWS
            else [
                ("Check Name", context.check_name, None),
                ("Type", context.check_type, None),
                ("Target", context.target, None),
                ("Status", f"{shown.emoji} {context.shown_status}", shown.colour),
                ("Response Time", latency, None),
                ("Agent", context.agent_name or "Unknown Agent", None),
                ("Timestamp", context.timestamp, None),
            ],
            error_message=None if context.success else context.error_message,
            detail=context.detail,
            http_status_code=context.http_status_code,
            job_said=JOB_SAID,
            job_output=(
                without_links(context.job_output) if context.job_output else None
            ),
        )

    async def _send_smtp(self, msg: EmailMessage) -> None:
        """
        Send email via async SMTP.

        Args:
            msg: The message to send

        Raises:
            RecipientsRefusedError: The server took the message for some of its
                recipients and refused it for others.
            Exception: If SMTP send fails
        """
        hostname = self.config["hostname"]
        port = self.config["port"]
        security = self.config.get("security", DEFAULT_SECURITY)
        ignore_tls = self.config.get("ignore_tls_error", False)
        username = self.config.get("username")
        password = self.config.get("password")
        timeout = self.config.get("timeout_seconds", 30)

        self.logger.debug(
            "SMTP connection params",
            extra={
                "smtp_hostname": hostname,
                "smtp_port": port,
                "security": security,
                "timeout_seconds": timeout,
            },
        )
        self.logger.debug(
            "SMTP authentication",
            extra={
                "username_set": bool(username),
                "password_set": bool(password),
            },
        )

        # Configure TLS context
        tls_context = None
        if security in ("ssl", "starttls"):
            tls_context = ssl.create_default_context()
            if ignore_tls:
                self.logger.debug("TLS certificate verification disabled")
                tls_context.check_hostname = False
                tls_context.verify_mode = ssl.CERT_NONE
            else:
                self.logger.debug("TLS certificate verification enabled")

        # Determine connection parameters
        use_tls = security == "ssl"
        start_tls = security == "starttls"

        self.logger.debug(
            "Connection mode",
            extra={"use_tls": use_tls, "start_tls": start_tls},
        )

        client = _MailClient(
            hostname=hostname,
            port=port,
            username=username,
            password=password,
            use_tls=use_tls,
            start_tls=start_tls,
            tls_context=tls_context,
            timeout=timeout,
        )
        client.handover = self.handover
        client.network = self.network
        self.logger.debug(
            "Attempting SMTP connection",
            extra={"smtp_hostname": hostname, "smtp_port": port},
        )
        async with client:
            refused, _ = await client.send_message(msg)
        if refused:
            named = [a for name in _RECIPIENT_FIELDS for a in self._addresses(name)]
            raise RecipientsRefusedError(
                refused=len(refused),
                recipients=len({address.addr_spec for address in named}),
                code=next(iter(refused.values()))[0],
            )
        self.logger.debug("SMTP send completed successfully")

    @classmethod
    def get_config_schema(cls) -> dict[str, Any]:
        """Get configuration schema for email provider."""
        return {
            "hostname": {
                "type": "string",
                "label": "Hostname",
                "single_line": True,
                "required": True,
                "placeholder": "smtp.gmail.com",
                "help_text": "Either enter the hostname of the server you want to connect to or localhost if you intend to use a locally configured mail transfer agent",
            },
            "port": {
                "type": "integer",
                "label": "Port",
                "required": True,
                "default": 587,
                "min": 1,
                "max": 65535,
                "placeholder": "587",
            },
            "security": {
                "type": "select",
                "label": "Security",
                "required": True,
                "default": DEFAULT_SECURITY,
                "options": [
                    {"value": "none", "label": "None (25)"},
                    {"value": "starttls", "label": "STARTTLS (587)"},
                    {"value": "ssl", "label": "SSL/TLS (465)"},
                ],
            },
            "ignore_tls_error": {
                "type": "boolean",
                "label": "Ignore TLS Error",
                "default": False,
            },
            "username": {
                "type": "string",
                "label": "Username",
                "required": False,
                "placeholder": "user@example.com",
            },
            "password": {
                "type": "password",
                "label": "Password",
                "required": False,
            },
            "from_email": {
                "type": "email",
                "label": "From Email",
                "single_address": True,
                "required": True,
                "placeholder": "notifications@example.com",
            },
            "to_email": {
                "type": "email",
                "label": "To Email",
                "required": True,
                "placeholder": "admin@example.com",
            },
            "cc": {
                "type": "email",
                "label": "CC",
                "required": False,
            },
            "bcc": {
                "type": "email",
                "label": "BCC",
                "required": False,
            },
            "custom_subject": {
                "type": "string",
                "label": "Custom Subject",
                "single_line": True,
                "required": False,
                "placeholder": "{{EMOJI}} {{NAME}}",
                "help_text": "Leave blank for default. Variables: {{NAME}}, {{HOSTNAME_OR_URL}}, {{STATUS}}, {{EMOJI}}, {{LATENCY}}, {{AGENT}}, {{TIMESTAMP}}",
            },
            "timeout_seconds": {
                "type": "integer",
                "label": "Timeout (seconds)",
                "required": False,
                "default": 30,
                "min": 1,
                "max": 300,
                "placeholder": "30",
                "help_text": "SMTP connection timeout in seconds (1-300)",
            },
        }

    @classmethod
    def get_provider_description(cls) -> str:
        """Get provider description."""
        return "Send notifications via email using SMTP. Supports Gmail, Office365, and custom SMTP servers."
