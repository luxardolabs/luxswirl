"""What a browser posts of the alert form as it is drawn, for each trigger type: a new
alert, whose trigger fields come from the templates the script copies in, and one that
is changed."""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any

import pytest
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import (
    make_agent,
    make_alert,
    make_alert_notification_mapping,
    make_check,
    make_notification_provider,
)
from fixtures.web_client import web_client_as
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration


class _Posted(HTMLParser):
    """The fields a browser posts: none inside a disabled fieldset, no unticked box. Those
    of a <template> are kept apart, by its data-trigger."""

    def __init__(self) -> None:
        super().__init__()
        self.fields: list[tuple[str, str]] = []
        self.templates: dict[str, list[tuple[str, str]]] = {}
        self._into = self.fields
        self._fieldsets: list[bool] = []
        self._select: tuple[str, list[str]] | None = None
        self._text: tuple[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {name: value or "" for name, value in attrs}
        if tag == "template":
            self._into = self.templates.setdefault(a.get("data-trigger", ""), [])
        elif tag == "fieldset":
            self._fieldsets.append("disabled" in a)
        elif tag == "option" and self._select:
            # The first stands until another is selected.
            if not self._select[1] or "selected" in a:
                self._select[1][:] = [a.get("value", "")]
        elif not a.get("name") or "disabled" in a or any(self._fieldsets):
            return
        elif tag == "select":
            self._select = (a["name"], [])
        elif tag == "textarea":
            self._text = (a["name"], "")
        elif tag == "input" and (
            a.get("type") not in ("checkbox", "radio") or "checked" in a
        ):
            self._into.append((a["name"], a.get("value", "")))

    def handle_data(self, data: str) -> None:
        if self._text:
            self._text = (self._text[0], self._text[1] + data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "template":
            self._into = self.fields
        elif tag == "fieldset":
            self._fieldsets.pop()
        elif tag == "select" and self._select:
            self._into.append((self._select[0], self._select[1][0]))
            self._select = None
        elif tag == "textarea" and self._text:
            # A browser drops the line break right after the tag.
            self._into.append((self._text[0], self._text[1].removeprefix("\n")))
            self._text = None


def _posted(page: str) -> _Posted:
    form = _Posted()
    form.feed(page)
    return form


_LATENCY = {"metric": "latency_ms", "operator": "<=", "value": 250.5}
_EDITS: list[tuple[str, dict[str, Any], dict[str, str]]] = [
    (
        "status_change",
        {"consecutive_failures": 7},
        {"trigger_consecutive_failures": "7"},
    ),
    ("no_data", {"missed_intervals": 4}, {"trigger_missed_intervals": "4"}),
    ("agent_offline", {"missed_intervals": 5}, {"trigger_missed_intervals": "5"}),
    (
        "threshold",
        _LATENCY,
        {
            "trigger_threshold_metric": "latency_ms",
            "trigger_threshold_limit": "value",
            "trigger_threshold_operator": "<=",
            "trigger_threshold_value": "250.5",
        },
    ),
    (
        "threshold",
        {"metric": "latency_ms", "operator": ">", "check_limit": True},
        {
            "trigger_threshold_metric": "latency_ms",
            "trigger_threshold_limit": "check",
        },
    ),
    (
        "ssl_cert_expiry",
        {"days_thresholds": [3, 30]},
        {
            "trigger_days_shown": "true",
            "trigger_days_threshold_3": "3",
            "trigger_days_threshold_30": "30",
        },
    ),
]


@pytest.mark.parametrize(("trigger", "config", "own"), _EDITS)
async def test_an_alert_that_is_changed(
    db: AsyncSession, trigger: str, config: dict[str, Any], own: dict[str, str]
) -> None:
    alert = make_alert(
        name='Down "now"',
        description="First\nsecond",
        trigger_type=trigger,
        trigger_config=config,
        is_global=True,
        resend_interval_minutes=15,
        max_resends=3,
        notify_on_recovery=False,
        custom_subject="{{NAME}}",
        custom_message="It is\n<b>down</b>",
    )
    ours, other = make_notification_provider(), make_notification_provider()
    db.add_all([alert, ours, other])
    await db.flush()
    db.add(
        make_alert_notification_mapping(
            alert_id=alert.id, notification_provider_id=ours.id
        )
    )
    await db.flush()
    async with web_client_as(db, "editor") as web:
        page = (await web.get(f"/alerts/{alert.id}/edit-form")).text

    fields = _posted(page).fields
    shown = [value for name, value in fields if name == "shown_providers"]
    assert sorted(shown) == sorted([str(ours.id), str(other.id)])
    rest = [(name, value) for name, value in fields if name != "shown_providers"]
    assert dict(rest) == {
        "name": 'Down "now"',
        "description": "First\nsecond",
        "trigger_type": trigger,
        **own,
        f"provider_{ours.id}": str(ours.id),
        "resend_interval_minutes": "15",
        "max_resends": "3",
        "custom_subject": "{{NAME}}",
        "custom_message": "It is\n<b>down</b>",
        "is_enabled": "true",
    }
    assert len(rest) == len(dict(rest))


async def test_a_new_alert(db: AsyncSession) -> None:
    await SettingsCoreService.ensure_default_settings(db)
    await SettingsCoreService.set_setting(db, "alert.default_consecutive_failures", 5)
    await SettingsCoreService.set_setting(db, "alert.default_latency_threshold", 250)
    agent = make_agent()
    usual = make_notification_provider(is_default_enabled=True)
    db.add_all([agent, usual, make_notification_provider()])
    await db.flush()
    db.add(make_check(agent_id=agent.id))
    await db.flush()
    async with web_client_as(db, "editor") as web:
        page = (await web.get("/alerts/create-form")).text

    form = _posted(page)
    assert dict(form.fields) == {
        "name": "",
        "description": "",
        "trigger_type": "",
        "is_global": "true",
        f"provider_{usual.id}": str(usual.id),
        "resend_interval_minutes": "",
        "max_resends": "",
        "notify_on_recovery": "true",
        "custom_subject": "",
        "custom_message": "",
        "is_enabled": "true",
    }
    # One template for each type offered, so the script finds what each asks.
    assert {trigger: dict(own) for trigger, own in form.templates.items()} == {
        "status_change": {"trigger_consecutive_failures": "5"},
        "threshold": {
            "trigger_threshold_metric": "latency_ms",
            "trigger_threshold_limit": "value",
            "trigger_threshold_operator": ">",
            "trigger_threshold_value": "250",
        },
        "ssl_cert_expiry": {"trigger_days_threshold_30": "30"},
        "no_data": {"trigger_missed_intervals": "3"},
        "agent_offline": {"trigger_missed_intervals": "3"},
    }
    for trigger in form.templates:
        assert f'<option value="{trigger}"' in page
    for days in (7, 14, 21, 30, 60, 90):
        assert f'name="trigger_days_threshold_{days}"' in page


async def test_the_checks_of_a_new_alert_wait_for_the_choice(db: AsyncSession) -> None:
    """The list is off until Specific is chosen, and then posts each check by its id."""
    agent = make_agent()
    db.add(agent)
    await db.flush()
    check = make_check(agent_id=agent.id)
    db.add(check)
    await db.flush()
    async with web_client_as(db, "editor") as web:
        page = (await web.get("/alerts/create-form")).text

    start = page.index('id="check-selector"')
    opened = page[page.rindex("<", 0, start) : page.index(">", start)]
    assert opened.startswith("<fieldset") and " disabled" in opened
    assert f'name="check_{check.id}"' in page
    assert f'value="{check.id}"' in page
