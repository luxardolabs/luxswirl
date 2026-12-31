"""An alert email's body opens with the emoji and the word of its subject, in its HTML
and in its plain text, and gives the check's status with an emoji of its own."""

import re

import pytest
from app.models.enum_model import AlertNews
from app.notifications.news import LOOKS
from app.notifications.providers.base import NotificationContext
from app.notifications.providers.email import EmailNotificationProvider

pytestmark = pytest.mark.unit

CONFIG = {
    "hostname": "smtp.example.com",
    "port": 587,
    "from_email": "alerts@example.com",
    "to_email": "ops@example.com",
}


@pytest.mark.parametrize("news", list(AlertNews), ids=lambda news: news.value)
def test_the_body_opens_as_the_subject_does(news: AlertNews) -> None:
    context = NotificationContext(
        check_name="Production API",
        check_type="http",
        target="https://api.example.com",
        agent_id=None,
        status="error" if news == AlertNews.DOWN else "success",
        success=news != AlertNews.DOWN,
        news=news,
    )
    message = EmailNotificationProvider(CONFIG)._build_message(context)
    parts = {
        kind: found.get_content().replace("\r\n", "\n")
        for kind in ("plain", "html")
        if (found := message.get_body((kind,))) is not None
    }
    look = LOOKS[news]
    shown = LOOKS[AlertNews(context.shown_status)].emoji

    assert message["Subject"].startswith(f"{look.emoji} {news}: Production API")
    assert parts["plain"].startswith(f"{look.emoji} {news}: Production API")
    heading = re.sub(
        "<[^>]+>", "", f"<h2{parts['html'].split('<h2')[1].split('</h2>')[0]}"
    )
    assert heading == f"{look.emoji} {news} Production API"
    assert f"{shown} {context.shown_status}</span>" in parts["html"]
    assert not set("✗✓○") & set("".join(parts.values()))
