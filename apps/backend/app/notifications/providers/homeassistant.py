"""
Home Assistant Notification Provider.

Sends notifications to Home Assistant via webhook.
"""

from typing import Any

import httpx
from fastapi.encoders import jsonable_encoder

from app.core.check_target_validator import blocked_target_error
from app.notifications.config_fields import require_fields
from app.notifications.providers._vetted_http import noting_steps, vetted_transport
from app.notifications.providers.base import (
    EXAMPLE_CONTEXT,
    BaseNotificationProvider,
    NotificationContext,
    provider_url,
)
from app.shared.credential_mask import mask_url_paths
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

logger = get_logger("luxswirl.notifications.homeassistant")


class HomeAssistantNotificationProvider(BaseNotificationProvider):
    """
    Home Assistant notification provider.

    Sends webhook notifications to Home Assistant for integration with
    automations, dashboards, and other Home Assistant features.
    """

    provider_type = "homeassistant"

    def validate_config(self, config: dict[str, Any]) -> None:
        """
        Validate Home Assistant provider configuration.

        Required fields:
        - post_url: Home Assistant webhook URL

        Optional fields:
        - timeout: Request timeout in seconds, 1 to 60 (default: 10)
        - verify_ssl: Whether to verify SSL certificates (default: True)
        """
        require_fields(config, "post_url")
        # The SSRF settings judge it as a webhook's: on save (`network_targets`)
        # and on every connection (`vetted_transport`).
        url = provider_url(config, "post_url")

        # Validate it looks like a Home Assistant webhook
        if "/api/webhook/" not in url:
            logger.warning(
                "URL doesn't appear to be a Home Assistant webhook endpoint "
                "(expected format: https://your-ha.com/api/webhook/webhook-id)",
                extra={"url": mask_url_paths(url)},
            )

    def network_targets(self) -> list[str]:
        """The webhook URL, which the SSRF settings judge when it is saved."""
        return [self.config["post_url"]]

    async def send(self, context: NotificationContext) -> bool:
        """
        Send notification to Home Assistant.

        Args:
            context: Notification context

        Returns:
            True if notification was sent successfully

        Raises:
            CheckTargetBlockedError: The SSRF settings refuse every address of its host.
            Exception: If notification fails to send
        """
        # Build request
        url = self.config["post_url"]
        timeout = self.config.get("timeout", 10)
        verify_ssl = self.config.get("verify_ssl", True)

        # Build Home Assistant-friendly payload (encode UUID/datetime at the wire boundary)
        payload = jsonable_encoder(self._build_ha_payload(context))

        # Send to Home Assistant, on an address the SSRF settings allow
        transport = vetted_transport(verify=verify_ssl, network=self.network)
        try:
            # Its status is the answer: the body, of any size, is not read.
            async with (
                httpx.AsyncClient(transport=transport, timeout=timeout) as client,
                client.stream(
                    "POST",
                    url,
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "User-Agent": "LuxSwirl-Monitor/1.0",
                    },
                    extensions=noting_steps(self.handover),
                ) as response,
            ):
                response.raise_for_status()
        except SsrfBlockedError as e:
            raise blocked_target_error(e) from e

        logger.info(
            "Home Assistant notification sent successfully",
            extra={"url": mask_url_paths(url), "status_code": response.status_code},
        )
        return True

    @classmethod
    def example_payload(cls) -> dict[str, Any] | None:
        example: dict[str, Any] = jsonable_encoder(
            cls._build_ha_payload(EXAMPLE_CONTEXT)
        )
        return example

    @staticmethod
    def _build_ha_payload(context: NotificationContext) -> dict[str, Any]:
        """
        Build Home Assistant-optimized payload.

        The whole of it is under `data`; `name`, `status` (up or down) and `msg` are
        the short form, for an automation that reads three top-level fields.

        Args:
            context: Notification context

        Returns:
            Payload dictionary optimized for Home Assistant
        """
        payload = {
            "event_type": "luxswirl_monitor_alert",
            "name": context.check_name,
            "status": "up" if context.success else "down",
            "msg": ("TEST: " if context.is_test else "") + context.headline,
            "data": {
                # Check information
                "check": {
                    "name": context.check_name,
                    "type": context.check_type,
                    "target": context.target,
                },
                # Agent information
                "agent": {
                    "id": context.agent_id,
                    "name": context.agent_name,
                },
                # Status
                "status": {
                    "current": context.status,
                    "previous": context.previous_status,
                    "success": context.success,
                    "is_recovery": context.is_recovery,
                },
                # Performance
                "performance": {
                    "latency_ms": context.latency_ms,
                    "http_status_code": context.http_status_code,
                },
                # Error details (if any)
                "error": (
                    {
                        "message": context.error_message,
                        "type": context.error_type,
                    }
                    if context.error_message
                    else None
                ),
                # What a heartbeat's job said as it failed, in its own words
                "job_output": context.job_output,
                # Alert information
                "alert": {
                    "name": context.alert_name,
                    "description": context.alert_description,
                    "detail": context.detail,
                    "consecutive_failures": context.consecutive_failures,
                },
                # Metadata
                "timestamp": context.timestamp,
                "is_test": context.is_test,
            },
        }

        return payload

    @classmethod
    def get_config_schema(cls) -> dict[str, Any]:
        """Get configuration schema for Home Assistant provider."""
        return {
            "post_url": {
                "type": "string",
                "label": "Post URL",
                "required": True,
                "help_text": "Home Assistant webhook URL (e.g., https://your-ha.com/api/webhook/webhook-id)",
                "placeholder": "https://home.example.com/api/webhook/your-webhook-id",
            },
            "timeout": {
                "type": "integer",
                "label": "Timeout (seconds)",
                "required": False,
                "default": 10,
                "min": 1,
                "max": 60,
                "help_text": "Request timeout in seconds (1-60)",
            },
            "verify_ssl": {
                "type": "boolean",
                "label": "Verify SSL Certificate",
                "required": False,
                "default": True,
                "help_text": "Verify SSL/TLS certificates (disable for self-signed certs)",
            },
        }

    @classmethod
    def get_provider_name(cls) -> str:
        """Get provider display name."""
        return "Home Assistant"

    @classmethod
    def get_provider_description(cls) -> str:
        """Get provider description."""
        return (
            "Send webhook notifications to Home Assistant for automation and alerting"
        )
