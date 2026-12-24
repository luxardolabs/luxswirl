"""
Email (SMTP) Notification Provider.
"""

import asyncio
import logging
import re
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import getaddresses
from types import TracebackType
from typing import Any, Literal

import aiosmtplib
from aiosmtplib.protocol import normalize_message_line_endings
from aiosmtplib.typing import Default, SMTPStatus

from app.notifications.config_fields import ConfigFieldError, require_fields
from app.notifications.email_templates import render_email
from app.notifications.providers.base import (
    BaseNotificationProvider,
    NotificationContext,
)

# What a config that names no security gets: its password never crosses the network
# unencrypted unless `none` is said.
DEFAULT_SECURITY = "starttls"

_RECIPIENT_HEADERS = ("To", "Cc", "Bcc")

# How long the goodbye after a message the server took may hold its attempt.
_QUIT_SECONDS = 1.0


class RecipientsRefusedError(Exception):
    """The mail server refused some of a message's recipients and took it for the
    others. Its message is the app's own: how many, and the first refusal's
    code, never an address or the server's text."""

    def __init__(self, *, refused: int, recipients: int, code: int) -> None:
        super().__init__(f"{refused} of {recipients} recipients refused (SMTP {code})")


class _MailClient(aiosmtplib.SMTP):
    """The SMTP client, noting when it hands the message over (its errors are the
    same types at every step of the conversation) and when the server took it, and
    hanging up at once when its attempt is cut off."""

    handed_over = False
    taken = False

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
        self.handed_over = True
        try:
            self.protocol.write(body + b".\r\n")
            answer = await self.protocol.read_response(timeout=wait)
        except aiosmtplib.SMTPServerDisconnected, aiosmtplib.SMTPTimeoutError:
            self.close()
            raise
        if answer.code != SMTPStatus.completed:
            raise aiosmtplib.SMTPDataError(answer.code, answer.message)
        self.taken = True
        return answer

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if isinstance(exc, asyncio.CancelledError):
            # A server that does not answer would not answer a QUIT either, and
            # waiting for it would outlast the attempt's lease.
            self.close()
            return
        if self.taken:
            # The message is delivered: a server that never answers the goodbye
            # must not end the attempt as failed, which would send it again.
            self.timeout = _QUIT_SECONDS
        await super().__aexit__(exc_type, exc, traceback)


class EmailNotificationProvider(BaseNotificationProvider):
    """
    Email notification provider using SMTP.

    Supports various SMTP configurations including Gmail, Office365, and custom SMTP servers.
    """

    provider_type = "email"
    _client: _MailClient | None = None

    @property
    def logger(self) -> logging.Logger:
        """Get logger instance (lazy initialization to ensure proper configuration)."""
        return logging.getLogger("luxswirl.notifications.email")

    def may_have_arrived(self, error: Exception) -> bool:
        """The message reached the recipients the server took it for; and it may
        have reached them all when it was handed over and no answer came. A
        server that never gave leave to send it has none of it."""
        if isinstance(error, RecipientsRefusedError):
            return True
        if isinstance(error, aiosmtplib.SMTPResponseException):
            return False
        return self._client is not None and self._client.handed_over

    def validate_config(self, config: dict[str, Any]) -> None:
        """
        Validate email provider configuration.

        Required fields:
        - hostname: SMTP server hostname
        - port: SMTP server port
        - from_email: Sender email address
        - to_email: Recipient email address(es)

        Optional fields:
        - username: SMTP authentication username
        - password: SMTP authentication password
        - security: "none", "starttls" (the default), or "ssl"
        - cc: CC recipients
        - bcc: BCC recipients
        - ignore_tls_error: Ignore TLS certificate errors
        - custom_subject: Custom subject template
        """
        require_fields(config, "hostname", "port", "from_email", "to_email")

        # Validate email addresses (basic validation)
        for email_field in ["from_email", "to_email"]:
            if "@" not in config[email_field]:
                raise ConfigFieldError(f"{email_field} must be an email address")

    async def send(self, context: NotificationContext) -> bool:
        """
        Send email notification.

        Args:
            context: Notification context

        Returns:
            True if email was sent successfully

        Raises:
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

    def _build_message(self, context: NotificationContext) -> MIMEMultipart:
        """
        Build MIME email message.

        Args:
            context: Notification context

        Returns:
            MIME multipart message
        """
        # Create message
        msg = MIMEMultipart("alternative")

        # Set headers
        msg["From"] = self.config["from_email"]
        msg["To"] = self.config["to_email"]

        # Optional CC/BCC
        if self.config.get("cc"):
            msg["Cc"] = self.config["cc"]
        if self.config.get("bcc"):
            msg["Bcc"] = self.config["bcc"]

        # Subject
        subject_template = (
            context.custom_subject
            or self.config.get("custom_subject")
            or self.get_default_subject_template()
        )
        # A header is one line: a break in the text put in it (an error's, a
        # target's) becomes a space.
        msg["Subject"] = " ".join(
            self.format_subject(context, subject_template).split()
        )

        # Body - plain text
        text_template = (
            context.custom_message
            or self.config.get("custom_message")
            or self.get_default_message_template()
        )
        text_body = self.format_message(context, text_template)

        # Body - HTML (enhanced version)
        html_body = self._build_html_body(context)

        # Attach both plain text and HTML
        part_text = MIMEText(text_body, "plain")
        part_html = MIMEText(html_body, "html")

        msg.attach(part_text)
        msg.attach(part_html)

        return msg

    def _build_html_body(self, context: NotificationContext) -> str:
        """
        Build HTML email body with nice formatting.

        Args:
            context: Notification context

        Returns:
            HTML email body
        """
        if context.success:
            status_color, status_text = "#10b981", "✓ UP"  # green
        else:
            status_color, status_text = "#ef4444", f"✗ {context.status_label}"  # red
        latency = (
            f"{context.latency_ms:.2f}ms" if context.latency_ms is not None else "N/A"
        )
        return render_email(
            "check_status.html",
            status_color=status_color,
            status_text=status_text,
            check_name=context.check_name,
            # (label, value, colour or None)
            fields=[
                ("Check Name", context.check_name, None),
                ("Type", context.check_type, None),
                ("Target", context.target, None),
                ("Status", status_text, status_color),
                ("Response Time", latency, None),
                ("Agent", context.agent_name or "Unknown Agent", None),
                ("Timestamp", context.timestamp, None),
            ],
            error_message=None if context.success else context.error_message,
            detail=context.detail,
            http_status_code=context.http_status_code,
        )

    async def _send_smtp(self, msg: MIMEMultipart) -> None:
        """
        Send email via async SMTP.

        Args:
            msg: MIME message to send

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

        self._client = _MailClient(
            hostname=hostname,
            port=port,
            username=username,
            password=password,
            use_tls=use_tls,
            start_tls=start_tls,
            tls_context=tls_context,
            timeout=timeout,
        )
        self.logger.debug(
            "Attempting SMTP connection",
            extra={"smtp_hostname": hostname, "smtp_port": port},
        )
        async with self._client as client:
            refused, _ = await client.send_message(msg)
        if refused:
            named = getaddresses([str(msg[h]) for h in _RECIPIENT_HEADERS if msg[h]])
            raise RecipientsRefusedError(
                refused=len(refused),
                recipients=len({address for _, address in named if address}),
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
                "placeholder": "[{{STATUS}}] {{NAME}} - {{HOSTNAME_OR_URL}}",
                "help_text": "Leave blank for default. Variables: {{NAME}}, {{HOSTNAME_OR_URL}}, {{STATUS}}, {{LATENCY}}, {{AGENT}}, {{TIMESTAMP}}",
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
