"""What a receiver is told it will get is what a provider sends, and Home Assistant
gets three top-level fields beside the nested ones."""

from __future__ import annotations

from typing import Any

import pytest
from app.notifications.providers.base import EXAMPLE_CONTEXT, NotificationContext
from app.notifications.providers.homeassistant import HomeAssistantNotificationProvider
from app.services.core.admin_notification_core_service import (
    AdminNotificationCoreService,
)


def test_each_type_that_posts_json_shows_what_it_posts() -> None:
    examples = {
        info.type: info.example_payload
        for info in AdminNotificationCoreService.provider_types()
    }

    assert examples["email"] is None
    hook, home = examples["webhook"], examples["homeassistant"]
    assert hook is not None and home is not None
    assert hook["status"] == "error"
    assert hook["agent_id"] == str(EXAMPLE_CONTEXT.agent_id)
    assert home["data"]["error"] == {
        "message": EXAMPLE_CONTEXT.error_message,
        "type": EXAMPLE_CONTEXT.error_type,
    }


def _sent(**fields: Any) -> dict[str, Any]:
    context = NotificationContext(
        check_name="web", check_type="http", target="t", agent_id=None, **fields
    )
    return HomeAssistantNotificationProvider._build_ha_payload(context)


@pytest.mark.parametrize(
    ("fields", "status", "msg"),
    [
        (
            {"status": "error", "error_message": "refused"},
            "down",
            "web is DOWN: refused",
        ),
        ({"status": "no_data"}, "down", "web is NO DATA"),
        ({"status": "offline"}, "down", "web is OFFLINE"),
        ({"status": "success", "success": True}, "up", "web is UP"),
        (
            {"status": "success", "success": True, "detail": "expires in 5 days"},
            "up",
            "web is UP: expires in 5 days",
        ),
    ],
)
def test_home_assistant_gets_a_short_form(
    fields: dict[str, Any], status: str, msg: str
) -> None:
    payload = _sent(**fields)

    assert (payload["name"], payload["status"], payload["msg"]) == ("web", status, msg)
    assert payload["data"]["status"]["current"] == fields["status"]
