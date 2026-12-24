"""An email provider that names no security uses STARTTLS: its password crosses the
network unencrypted only when `none` is said."""

from __future__ import annotations

from typing import Any

import pytest
from app.notifications.providers.base import NotificationContext
from app.notifications.providers.email import EmailNotificationProvider
from fixtures.mail import replace_mail_client

CONFIG = {
    "hostname": "smtp.example.test",
    "port": 587,
    "username": "alerts",
    "password": "pw",
    "from_email": "alerts@example.test",
    "to_email": "ops@example.test",
}


@pytest.mark.parametrize(
    ("said", "start_tls", "use_tls"),
    [
        ({}, True, False),
        ({"security": "starttls"}, True, False),
        ({"security": "ssl"}, False, True),
        ({"security": "none"}, False, False),
    ],
    ids=["unsaid", "starttls", "ssl", "none"],
)
async def test_only_none_sends_unencrypted(
    monkeypatch: pytest.MonkeyPatch,
    said: dict[str, str],
    start_tls: bool,
    use_tls: bool,
) -> None:
    used: dict[str, Any] = {}

    async def send(message: Any, **settings: Any) -> tuple[dict[str, Any], str]:
        used.update(settings)
        return {}, "OK"

    replace_mail_client(monkeypatch, send)
    provider = EmailNotificationProvider({**CONFIG, **said})

    await provider.send(
        NotificationContext(
            check_name="web",
            check_type="http",
            target="https://a.test",
            agent_id=None,
            status="error",
        )
    )

    assert (used["start_tls"], used["use_tls"]) == (start_tls, use_tls)
    assert (used["tls_context"] is not None) is (start_tls or use_tls)
