"""The outage the journeys make and take away: a heartbeat whose job said that it failed,
under a maintenance window, so nobody is notified. `journeys.py` imports from this module and loads
its fixture as a plugin (PYTEST_DONT_REWRITE)."""

from __future__ import annotations

import os
import re
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from own_agent import MADE, confirm, reloads
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Locator, Page

JOB = "browser_smoke_job"


def _window_row(page: Page) -> Locator:
    page.goto("/maintenance-windows?per_page=200")
    return page.get_by_role("row").filter(has_text=MADE)


def _heartbeats(page: Page) -> Locator:
    page.goto(f"/dashboard?search={JOB}")
    return page.locator("[data-check-id]").get_by_role("heading", name=JOB, exact=True)


def _remove_outage(page: Page) -> None:
    """The heartbeat first, so nothing of it is left to tell when its window goes."""
    if _heartbeats(page).count():
        _heartbeats(page).click()
        with reloads(page):
            confirm(
                page.locator("#check-detail-panel").get_by_role("button", name="Delete")
            )
        until = time.monotonic() + 60
        while _heartbeats(page).count():
            assert time.monotonic() < until, "the heartbeat is still there"
    row = _window_row(page)
    if row.count():
        confirm(row.get_by_role("button", name="Delete"))
        expect(row).to_have_count(0)


@pytest.fixture
def own_outage(page_as: Callable[[str], Page]) -> Iterator[Page]:
    """The editor's browser, and a heartbeat whose job said that it failed. A window
    covers it from before it did, so nobody is notified."""
    page = page_as("editor")
    _remove_outage(page)
    try:
        page.goto("/dashboard")
        page.get_by_role("button", name="New Heartbeat").click()
        panel = page.get_by_role("dialog")
        panel.get_by_role("textbox", name="Name", exact=True).fill(JOB)
        panel.get_by_role("button", name="Create Heartbeat").click()
        failed = panel.get_by_text(re.compile(r"/fail$"))
        expect(failed).to_be_visible()
        address = failed.inner_text().rpartition(" ")[2]
        assert address.startswith(os.environ["SMOKE_URL"].rstrip("/") + "/")

        page.goto("/maintenance-windows")
        page.get_by_role("button", name="New Window").click()
        panel.get_by_role("textbox", name="Name", exact=True).fill(MADE)
        panel.get_by_label("Time zone").fill("UTC")
        ends = datetime.now(UTC) + timedelta(hours=1)
        panel.get_by_role("textbox", name="Ends", exact=True).fill(
            ends.strftime("%Y-%m-%dT%H:%M")
        )
        panel.get_by_role("checkbox", name=JOB).check()
        with reloads(page):
            panel.get_by_role("button", name="Create Window").click()
        expect(_window_row(page).get_by_role("button", name="End now")).to_be_visible()

        said = page.request.post(address)
        assert said.ok, f"the job's call was answered {said.status}"
        yield page
    finally:
        _remove_outage(page)


def outage_row(page: Page) -> Locator:
    """The suite's own outage on the page of outages, whose list is kept a while: one of
    a heartbeat an earlier journey deleted may be on it still, by the same name."""
    page.goto(f"/dashboard?search={JOB}")
    named = page.get_by_role("heading", name=JOB, exact=True)
    check = page.locator("[data-check-id]").filter(has=named)
    own = check.first.get_attribute("data-check-id")
    page.goto("/outages")
    return page.get_by_role("row").filter(has=page.locator(f"[hx-get*='{own}']"))
