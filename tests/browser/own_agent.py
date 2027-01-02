"""The agent the journeys register for themselves, with its key and its checks: made, used and
taken away again, on a stack that people use. `journeys.py` imports from this module and loads its
fixtures as a plugin; pytest warns of a plugin that is imported already, unless its docstring says
PYTEST_DONT_REWRITE."""

from __future__ import annotations

import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Browser, Locator, Page

MADE = "browser-smoke"
CONFIRMS = re.compile(r"^Delete (agent|anyway)$")
AGENT_API = "/api/v1/agent"
# What an agent says it can do for a check to be given it (app.shared.agent_protocol).
FEATURES = ["accepted-statuses", "latency-limit", "request-settings"]
# An address of the documentation's range: nothing answers there, and no agent asks it.
NOWHERE = "192.0.2.10"


def confirm(button: Locator) -> None:
    """The click that asks, and the one that confirms."""
    button.click()
    button.click()


@contextmanager
def reloads(page: Page) -> Iterator[None]:
    """The page loads again by itself."""
    with page.expect_event("load", timeout=60_000):
        yield


def shown_after_reloads(page: Page, wanted: Locator, seconds: int = 60) -> None:
    """Load the page until it shows what a worker, or a list kept a while, is yet to."""
    until = time.monotonic() + seconds
    while not wanted.count():
        assert time.monotonic() < until, f"not shown in {seconds} s: {wanted}"
        page.reload(wait_until="networkidle")
    expect(wanted.first).to_be_visible()


@dataclass
class OwnAgent:
    """An agent this suite registered: the suite answers for it where a job needs it."""

    id: str
    key: str
    page: Page

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        answer = self.page.request.post(
            AGENT_API + path,
            data=body,
            headers={"Authorization": f"Bearer {self.key}"},
        )
        assert answer.ok, f"{path} answered {answer.status}"
        data: dict[str, Any] = answer.json()["data"]
        return data

    def heartbeat(self) -> list[dict[str, Any]]:
        """Say that it runs; answers the jobs that wait for it."""
        given = self.post(
            "/heartbeat",
            {
                "agent_id": self.id,
                "timestamp": datetime.now(UTC).isoformat(),
                "features": FEATURES,
            },
        )
        jobs: list[dict[str, Any]] = given["jobs"]
        return jobs

    def run_scan(self, hosts: list[dict[str, Any]]) -> None:
        """Take the one job that waits, and answer that it found `hosts`."""
        (job,) = self.heartbeat()
        self.post(f"/jobs/{job['job_id']}/start", {})
        self.post(
            f"/jobs/{job['job_id']}/results",
            {
                "status": "completed",
                "result": {
                    "hosts_scanned": 14,
                    "hosts_responding": len(hosts),
                    "discovered_hosts": hosts,
                },
            },
        )


@contextmanager
def signed_in(browser: Browser, state: str) -> Iterator[Page]:
    """A page no watch judges: to make what the journeys need, and for a journey that
    means to be refused."""
    context = browser.new_context(
        base_url=os.environ["SMOKE_URL"].rstrip("/"), storage_state=state
    )
    try:
        yield context.new_page()
    finally:
        context.close()


def agent_card(page: Page) -> Locator:
    return page.locator(".card").filter(
        has=page.get_by_role("heading", name=MADE, exact=True)
    )


def edit_agent(page: Page) -> Locator:
    page.goto(f"/agents?search={MADE}")
    agent_card(page).get_by_role("button", name="Edit").click()
    panel = page.get_by_role("dialog")
    expect(panel.get_by_label("Agent Name")).to_be_visible()
    return panel


def approve_agent(page: Page) -> None:
    page.goto("/agents")
    waiting = page.locator("[id^=pending-agent-]").filter(has_text=MADE)
    if waiting.count():
        waiting.get_by_role("button", name="Approve").click()
        expect(waiting).to_have_count(0)


def remove_agent(page: Page) -> None:
    """The agent and what it owns, checks and jobs, one left waiting too."""
    approve_agent(page)
    page.goto(f"/agents?search={MADE}")
    if not agent_card(page).count():
        return
    panel = edit_agent(page)
    panel.get_by_role("button", name="Delete", exact=True).click()
    expect(panel.get_by_text("This deletes the agent")).to_be_visible()
    panel.get_by_label("to confirm").fill(MADE)
    with reloads(page):
        panel.get_by_role("button", name=CONFIRMS).click()
    page.goto(f"/agents?search={MADE}")
    expect(agent_card(page)).to_have_count(0)


def key_card(page: Page) -> Locator:
    page.goto("/settings/registration-keys")
    return page.locator("[id^=key-]").filter(
        has=page.get_by_role("heading", name=MADE, exact=True)
    )


def revoke_key(page: Page) -> None:
    card = key_card(page)
    if card.count():
        with reloads(page):
            confirm(card.get_by_role("button", name="Revoke", exact=True))
        expect(key_card(page)).to_have_count(0)


def new_key(page: Page) -> str:
    page.goto("/settings/registration-keys")
    page.get_by_role("button", name="New Registration Key").click()
    panel = page.get_by_role("dialog")
    panel.get_by_placeholder("e.g., Production Agents").fill(MADE)
    panel.get_by_role("button", name="Create Key").click()
    shown = panel.locator("#registration-key-value")
    expect(shown).to_be_visible()
    return shown.inner_text().strip()


def register_agent(page: Page, key: str) -> OwnAgent:
    asked = page.request.post(
        f"{AGENT_API}/register",
        data={"hostname": MADE, "version": "0"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert asked.ok, f"the registration was answered {asked.status}"
    given = asked.json()["data"]
    approve_agent(page)
    recovered = page.request.post(
        f"{AGENT_API}/{given['agent_id']}/recover-key",
        headers={
            "Authorization": f"Bearer {key}",
            "X-Agent-Recovery-Secret": given["recovery_secret"],
        },
    )
    assert recovered.ok, f"the key was answered {recovered.status}"
    return OwnAgent(given["agent_id"], recovered.json()["data"]["api_key"], page)


@pytest.fixture(scope="module")
def own_agent(browser: Browser, auth_state: Callable[[str], str]) -> Iterator[OwnAgent]:
    """An approved agent that no process runs, for every journey that needs one. It is
    to be heard from every 10 minutes, so no alert says that it went silent meanwhile."""
    with signed_in(browser, auth_state("admin")) as page:
        remove_agent(page)
        revoke_key(page)
        try:
            agent = register_agent(page, new_key(page))
            panel = edit_agent(page)
            panel.get_by_label("Agent Name").fill(MADE)
            panel.locator("#heartbeat_interval").fill("600")
            with reloads(page):
                panel.get_by_role("button", name="Save Changes").click()
            agent.heartbeat()
            yield agent
        finally:
            remove_agent(page)
            revoke_key(page)


def new_check(page: Page, agent: OwnAgent, name: str, **fields: str) -> Locator:
    """The form of a new http check of the suite's agent, filled in."""
    page.goto("/dashboard")
    page.get_by_role("button", name="New Check").click()
    panel = page.get_by_role("dialog")
    panel.get_by_label("Check Type").select_option("http")
    panel.get_by_role("combobox", name="Agent", exact=True).select_option(agent.id)
    panel.get_by_label("Display Name").fill(name)
    panel.get_by_role("spinbutton", name="Interval (seconds)", exact=True).fill("3600")
    panel.get_by_role("textbox", name="Target", exact=True).fill(f"https://{NOWHERE}/")
    for label, value in fields.items():
        panel.get_by_role("textbox", name=label, exact=True).fill(value)
    return panel


def own_checks(page: Page, agent: OwnAgent) -> Locator:
    # A page left open asks the server again by itself: gone while it waits for an
    # answer, it reports the request cut off.
    page.wait_for_function("() => !document.querySelector('.htmx-request')")
    page.goto("about:blank")
    page.goto(f"/dashboard?agent_id={agent.id}")
    return page.locator("[data-check-id]").filter(has=page.get_by_role("heading"))


def open_check(page: Page, agent: OwnAgent, name: str) -> Locator:
    own_checks(page, agent).get_by_role("heading", name=name, exact=True).click()
    panel = page.locator("#check-detail-panel")
    expect(panel.get_by_role("heading", name=name, exact=True)).to_be_visible()
    return panel


@pytest.fixture
def own_check(
    page_as: Callable[[str], Page], own_agent: OwnAgent
) -> Iterator[tuple[Page, str]]:
    """The editor's browser, and the name of a check they made; it goes with its agent."""
    page = page_as("editor")
    name = f"{MADE}-check"
    panel = new_check(page, own_agent, name)
    panel.get_by_placeholder("Type a tag").fill(MADE)
    panel.get_by_role("button", name="Add", exact=True).click()
    with reloads(page):
        panel.get_by_role("button", name="Create Check").click()
    try:
        yield page, name
    finally:
        detail = open_check(page, own_agent, name)
        with reloads(page):
            confirm(detail.get_by_role("button", name="Delete"))
        row = own_checks(page, own_agent).get_by_role("heading", name=name, exact=True)
        until = time.monotonic() + 60
        while row.count() and time.monotonic() < until:
            page.reload(wait_until="networkidle")
        expect(row).to_have_count(0)
