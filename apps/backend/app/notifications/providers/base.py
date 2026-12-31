"""
Base Notification Provider - Abstract class for all notification providers.
"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.models.enum_model import AlertNews, ShownStatus
from app.notifications.config_fields import ConfigFieldError, read_config
from app.notifications.news import (
    CERTIFICATE_DETAIL,
    LOOKS,
    PLATFORM_NEWS,
    STATUS_NEWS,
    NewsLook,
    error_reason,
    latency_text,
    one_line,
    shortened,
)
from app.schemas.setting_schema import NetworkProtection

# A provider built without the stored settings: the cloud-metadata range blocked,
# private networks allowed, as both settings ship.
DEFAULT_NETWORK = NetworkProtection(
    block_cloud_metadata=True, block_private_networks=False
)

_VARIABLE = re.compile(r"\{\{[A-Z_]+\}\}")

# The longest URL a provider takes: what browsers and most servers accept. Every
# reader of the provider (the list, the masking, each delivery) pays for it.
MAX_PROVIDER_URL_LENGTH = 2048


def provider_url(config: dict[str, Any], field: str) -> str:
    """`config[field]` as a URL a provider can send to: http or https, at most
    MAX_PROVIDER_URL_LENGTH characters, with a host the client can read. The error
    never quotes the value: its path can be the endpoint's credential.

    Raises:
        ConfigFieldError: The value is no such URL.
    """
    url: str = config[field]
    if len(url) > MAX_PROVIDER_URL_LENGTH:
        raise ConfigFieldError(
            f"{field} must be at most {MAX_PROVIDER_URL_LENGTH} characters"
        )
    if not url.startswith(("http://", "https://")):
        raise ConfigFieldError(f"{field} must start with http:// or https://")
    try:
        _ = urlsplit(url).port
        host = httpx.URL(url).host
    except ValueError, httpx.InvalidURL:
        raise ConfigFieldError(f"{field} is not a valid URL") from None
    if not host:
        raise ConfigFieldError(f"{field} must name a host")
    return url


@dataclass
class NotificationContext:
    """
    Context data for notifications.

    Contains all the information needed to render and send a notification.
    """

    # Check information (required)
    check_name: str
    check_type: str
    target: str
    agent_id: UUID | None
    status: str  # "success", "error", "no_data" (a silent check), "offline" (an agent)

    # Optional fields
    agent_name: str | None = None
    success: bool = False
    previous_status: str | None = None
    latency_ms: float | None = None
    timestamp: str | None = None
    error_message: str | None = None
    error_type: str | None = None
    http_status_code: int | None = None
    alert_name: str | None = None
    alert_description: str | None = None
    is_recovery: bool = False
    consecutive_failures: int = 0
    custom_subject: str | None = None
    custom_message: str | None = None
    # What the alert found, said in a line, for a trigger whose news is not the
    # check's status (an SSL certificate's expiry): shown even on a success.
    detail: str | None = None
    metadata: dict[str, Any] | None = None
    # The notification's own id, the same at every attempt to deliver it; none on
    # a test send.
    notification_id: UUID | None = None
    # Sent by a person trying a provider out: nothing happened to the check.
    is_test: bool = False
    # `error_message` as a viewer reads it, decided where the result is known: the
    # message is read later, when nothing says any more what its error may quote.
    viewer_error: str | None = None
    # The alert's finding (an `AlertNews`), when it is not the check's status; read
    # through `told`. Any value is taken: another release may have queued it.
    news: Any = None
    # What a heartbeat's job said as it failed: the words of whoever holds its
    # address, so it is shown as theirs, as text, and never in a subject.
    job_output: str | None = None

    @property
    def told(self) -> AlertNews:
        """The news: what the alert found, else the check's own status."""
        return AlertNews.known(self.news) or AlertNews(self.status_label.value)

    @property
    def look(self) -> NewsLook:
        """How the news looks."""
        return LOOKS[self.told]

    @property
    def shown_status(self) -> str:
        """The status a message's own text gives, which never denies the news: the
        end of a silence says that data came, not that the check is up."""
        return self.told if self.told in STATUS_NEWS else self.status_label

    @property
    def reason(self) -> str:
        """Why, in a few words, for the news that has a why."""
        why = ""
        match self.told:
            case AlertNews.DOWN:
                why = error_reason(
                    self.error_message,
                    self.viewer_error,
                    self.check_type,
                    self.target,
                )
            case AlertNews.SLOW | AlertNews.LATENCY | AlertNews.LATENCY_OK:
                if self.latency_ms is not None:
                    why = latency_text(self.latency_ms)
            case AlertNews.CERTIFICATE | AlertNews.CERTIFICATE_OK:
                # Without the date it could not read, which is anything at all.
                why = (self.detail or "").removeprefix(CERTIFICATE_DETAIL)
                why = why.partition(" (")[0]
            case AlertNews.PROBLEM | AlertNews.NEW_HEARTBEAT:
                why = self.detail or ""
        return shortened(one_line(why))

    @property
    def subject(self) -> str:
        """The news as an email's subject: `🔴 DOWN: Production API - why`."""
        name = self.check_name
        if self.told in (AlertNews.OFFLINE, AlertNews.ONLINE):
            name = name.removeprefix("Agent ")
        line = f"{self.look.emoji} {self.told}: {one_line(name)}"
        return f"{line} - {self.reason}" if self.reason else line

    @property
    def headline(self) -> str:
        """The news in one line: the check, its status, and why."""
        news = self.detail or self.error_message
        if self.told in PLATFORM_NEWS:
            return f"{self.told}: {self.check_name}" + (f": {news}" if news else "")
        return f"{self.check_name} is {self.status_label}" + (
            f": {news}" if news else ""
        )

    @property
    def status_label(self) -> ShownStatus:
        """The status a person reads."""
        if self.success:
            return ShownStatus.UP
        return {
            "no_data": ShownStatus.NO_DATA,
            "offline": ShownStatus.OFFLINE,
        }.get(self.status, ShownStatus.DOWN)


# What a person reads in a test send.
TEST_NOTE = "This is a test notification: no alert was triggered."

# A check that went down, for `example_payload`.
EXAMPLE_CONTEXT = NotificationContext(
    check_name="Production API",
    check_type="http",
    target="https://api.example.com/health",
    agent_id=UUID("00000000-0000-4000-8000-000000000001"),
    agent_name="prod-agent-01",
    status="error",
    timestamp="2026-01-15T14:32:01+00:00",
    latency_ms=30000.0,
    error_message="Connection timeout after 30 seconds",
    error_type="timeout_error",
    alert_name="API Down",
    alert_description="Alerts when the production API fails",
)


@dataclass
class Handover:
    """What became of the one message an attempt sends, noted at each step as it
    happens. What the attempt then ends in (an error at a later step, the cut-off,
    a goodbye never answered) changes none of it."""

    # The endpoint was sent the whole message.
    given: bool = False
    # What it said of it: True that it took it, False that it did not, None that
    # it has said nothing that can be read.
    taken: bool | None = None


class BaseNotificationProvider(ABC):
    """
    Abstract base class for all notification providers.

    All notification providers (Email, Webhook, HomeAssistant, etc.)
    must inherit from this class and implement the required methods. An
    instance makes one attempt at one notification, and notes its steps in
    `handover`.
    """

    # Provider type identifier (must be unique)
    provider_type: ClassVar[str] = ""

    def __init__(
        self,
        config: dict[str, Any],
        network: NetworkProtection | None = None,
        *,
        stored: bool = False,
    ):
        """
        Initialize the notification provider with configuration.

        Args:
            config: Provider-specific configuration dictionary, read by the
                types of `get_config_schema` (`read_config`)
            network: The SSRF settings its connections are held to
            stored: The configuration is a saved provider's, not one to save

        Raises:
            ValueError: If configuration is invalid
        """
        self.handover = Handover()
        self.stored = stored
        self.config = read_config(self.get_config_schema(), config, stored=stored)
        self.validate_config(self.config)
        self.network = network or DEFAULT_NETWORK

    def may_have_arrived(self) -> bool:
        """Whether a send that failed was received all the same, by somebody, or
        may have been: the endpoint took the message, or was sent the whole of
        it and never said that it refused it."""
        return self.handover.given and self.handover.taken is not False

    def network_targets(self) -> list[str]:
        """The operator-given URLs and hosts this provider connects to, which the SSRF
        settings judge when it is saved. A provider that opens no such connection names none."""
        return []

    @abstractmethod
    def validate_config(self, config: dict[str, Any]) -> None:
        """
        Validate the provider configuration, past each field's own type.

        Args:
            config: Configuration dictionary to validate, its fields typed

        Raises:
            ValueError: If configuration is invalid
        """

    @abstractmethod
    async def send(self, context: NotificationContext) -> bool:
        """
        Send a notification using this provider.

        Args:
            context: Notification context containing all relevant data

        Returns:
            True if notification was sent successfully, False otherwise

        Raises:
            Exception: If notification fails to send (will be logged)
        """

    @classmethod
    @abstractmethod
    def get_config_schema(cls) -> dict[str, Any]:
        """
        Get the configuration schema for this provider.

        Returns a schema describing all configuration fields needed for this
        provider. Used for dynamic form generation in the UI, and to read
        each field as its type (`app.notifications.config_fields`). An
        `integer` has a `min` and a `max`; a text field marked `single_line`
        takes no line break, and an `email` one holds addresses separated by
        commas, or one alone when marked `single_address`.

        Returns:
            Dictionary describing configuration fields

        Example:
            {
                "hostname": {
                    "type": "string",
                    "label": "SMTP Hostname",
                    "required": True,
                    "help_text": "SMTP server hostname"
                },
                "port": {
                    "type": "integer",
                    "label": "Port",
                    "default": 587,
                    "min": 1,
                    "max": 65535,
                    "required": True
                }
            }
        """

    @classmethod
    def get_provider_name(cls) -> str:
        """
        Get human-readable name of this provider.

        Returns:
            Provider display name
        """
        return cls.provider_type.replace("_", " ").title()

    @classmethod
    def get_provider_description(cls) -> str:
        """
        Get description of this provider.

        Returns:
            Provider description
        """
        return f"{cls.get_provider_name()} notification provider"

    @classmethod
    def example_payload(cls) -> dict[str, Any] | None:
        """The JSON this provider posts for a check that went down, built as a real
        one is; None for a provider that posts none."""
        return None

    def format_subject(
        self,
        context: NotificationContext,
        template: str | None = None,
    ) -> str:
        """
        Format notification subject line with variable substitution.

        Args:
            context: Notification context
            template: Custom subject template (`context.subject` if None)

        Returns:
            Formatted subject line
        """
        if not template:
            return context.subject

        return self._substitute_variables(template, context)

    def format_message(
        self,
        context: NotificationContext,
        template: str | None = None,
    ) -> str:
        """
        Format notification message body with variable substitution.

        Args:
            context: Notification context
            template: Custom message template (uses default if None)

        Returns:
            Formatted message body
        """
        if not template and context.told in PLATFORM_NEWS:
            return (
                f"{context.look.emoji} {context.headline}\n"
                f"Timestamp: {context.timestamp or 'N/A'}"
            )
        if not template:
            shown = LOOKS[AlertNews(context.shown_status)]
            template = self.get_default_message_template().replace(
                "{{STATUS}}", f"{shown.emoji} {context.shown_status}"
            )
            template = (
                f"{context.look.emoji} {context.told}: {{{{NAME}}}}\n\n{template}"
            )

        return self._substitute_variables(template, context)

    def _substitute_variables(self, template: str, context: NotificationContext) -> str:
        """
        Substitute template variables with actual values.

        Supports the following variables:
        - {{NAME}} - Check name
        - {{HOSTNAME_OR_URL}} - Target
        - {{STATUS}} - Status (UP, DOWN, NO DATA, OFFLINE)
        - {{EMOJI}} - The emoji of what the alert found
        - {{LATENCY}} - Response time
        - {{AGENT}} - Agent name/ID
        - {{TIMESTAMP}} - When check ran
        - {{ERROR_MESSAGE}} - Error details
        - {{DETAIL}} - What the alert found (an SSL certificate's expiry)
        - {{TYPE}} - Check type
        - {{ALERT}} - Alert name

        A value is text: one that looks like a variable is not read as one.

        Args:
            template: Template string with {{VARIABLES}}
            context: Notification context

        Returns:
            Template with variables substituted
        """
        replacements = {
            "{{NAME}}": context.check_name,
            "{{HOSTNAME_OR_URL}}": context.target,
            "{{STATUS}}": (
                context.told if context.told in PLATFORM_NEWS else context.status_label
            ),
            "{{EMOJI}}": context.look.emoji,
            "{{LATENCY}}": (
                f"{context.latency_ms:.2f}ms" if context.latency_ms else "N/A"
            ),
            "{{AGENT}}": context.agent_name or "Unknown Agent",
            "{{TIMESTAMP}}": context.timestamp or "N/A",
            "{{ERROR_MESSAGE}}": context.error_message or "No error",
            "{{DETAIL}}": context.detail or "N/A",
            "{{TYPE}}": context.check_type,
            "{{ALERT}}": context.alert_name or "Unknown Alert",
            "{{HTTP_STATUS}}": (
                str(context.http_status_code) if context.http_status_code else "N/A"
            ),
        }

        return _VARIABLE.sub(
            lambda found: str(replacements.get(found[0], found[0])), template
        )

    @classmethod
    def get_default_message_template(cls) -> str:
        """
        Get default message body template.

        Returns:
            Default message template
        """
        return """
Check: {{NAME}}
Type: {{TYPE}}
Target: {{HOSTNAME_OR_URL}}
Status: {{STATUS}}
Latency: {{LATENCY}}
Agent: {{AGENT}}
Timestamp: {{TIMESTAMP}}
Error: {{ERROR_MESSAGE}}
Detail: {{DETAIL}}
""".strip()

    def __repr__(self) -> str:
        """Generate a helpful repr string."""
        return f"<{self.__class__.__name__}(type={self.provider_type!r})>"
