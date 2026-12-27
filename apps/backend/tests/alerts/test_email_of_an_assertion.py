"""What an alert sends of a check that failed an assertion: which one, with every
address cut to its host and every credential masked, and nothing of a kept answer."""

from __future__ import annotations

import pytest
from app.models.check_result_model import CheckResult
from app.models.notification_log_model import NotificationLog
from app.shared.agent_protocol import AGENT_FEATURES
from fixtures.alert_inbox import NAME, STATUS, body, inbox
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

ANSWER = "<title>Sign in</title> Signed in as jane@example.test, session 8c1f77"
TITLE = 'password="correct horse battery" https://fw.example.net/login?token=tok3n-of-the-page'
# As the agent quotes a title (`_assertions.shown`).
FOUND = f'Assertion 1: the title does not contain "Welcome": it is "{TITLE}"'


async def test_a_failed_assertion_is_named_and_its_kept_answer_is_not_sent(
    db: AsyncSession,
) -> None:
    config = {
        "assertions": [{"on": "title", "op": "contains", "value": "Welcome"}],
        "keep_failed_answer": True,
    }
    async with inbox(db, "status_change", STATUS, check_config=config) as box:
        box.scene.agents[0].features = list(AGENT_FEATURES)
        await box.report(
            0,
            False,
            error=FOUND,
            error_kind="content_mismatch",
            http_status_code=200,
            response_data=ANSWER,
        )

    # Kept, for an editor to open.
    assert await db.scalar(select(CheckResult.response_data)) == ANSWER
    (subject,) = box.subjects
    assert subject.startswith(f"🔴 DOWN: {NAME} - Assertion 1: the title does not")
    sent = [box.server.messages[0], subject]
    sent += [body(box.messages[0], kind) for kind in ("plain", "html")]
    log = (await db.scalars(select(NotificationLog))).one()
    sent += [str(log.payload), str(log.error_message)]
    for text in sent:
        assert "tok3n-of-the-page" not in text
        assert "horse" not in text
        assert "jane@example.test" not in text
        assert "8c1f77" not in text
