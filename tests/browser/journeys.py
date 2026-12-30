# luxarch:browser-smoke-journeys asset v2 - emitted once by `luxarch --emit browser-smoke-journeys`; this file is yours, and re-emitting never replaces it.
"""LuxSwirl's browser-smoke settings, sign-in and journeys (tests/browser/journeys.py).

`make smoke-browser` runs it with the guard's conftest.py and test_pages.py beside it, against the
deployed dev stack. A journey proves the browser half (a panel opens, a form posts, a script runs);
permissions and data are the pytest suite's. Each leaves the stack as it found it, a failed one too.
What they write is their own, by a name no person's has: a private status page, an agent that no
process runs, its checks and jobs, a heartbeat under a maintenance window, a registration key, an API
token, a user who is locked out; two settings are changed and put back. What is left is a record of each
revoked key and token. An agent registers once a run, and a server takes 5 registrations an hour from one
address; it takes 10 sign-ins in 15 minutes, and a run needs 8, the last 5 of them at its end.
--playbook browser-smoke.
"""

from __future__ import annotations

import base64
import os
import re
import secrets
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from own_agent import (
    MADE,
    NOWHERE,
    OwnAgent,
    agent_card,
    confirm,
    edit_agent,
    key_card,
    new_check,
    open_check,
    own_checks,
    reloads,
    revoke_key,
    shown_after_reloads,
    signed_in,
)
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Browser, Locator, Page, Route

# The fixtures own_agent and own_check.
pytest_plugins = ("own_agent",)

# Dev-stack users of these roles alone (SMOKE_BROWSER_ENV_FILE holds their passwords).
ROLES: tuple[str, ...] = ("viewer", "editor", "admin")

# Pages for one or two roles: the suite has each of them open it, and every other role refused.
EDITORS = ("editor", "admin")
ADMINS = ("admin",)
PAGES_FOR: dict[str, tuple[str, ...]] = {
    "/alerting/outside-watch": ADMINS,
    "/alerting/platform-alerts/new": EDITORS,
    "/alerting/starter-alerts": EDITORS,
    "/checks/assignment-mode-selector": EDITORS,
    "/checks/retry-room": EDITORS,
    "/checks/create-form": EDITORS,
    "/heartbeat-groups/new": EDITORS,
    "/heartbeats/new": EDITORS,
    "/heartbeats/schedule-preview": EDITORS,
    "/maintenance-windows/new": EDITORS,
    "/notification-providers/create-form": EDITORS,
    "/database-health": ADMINS,
    "/database-health/chart-data": ADMINS,
    "/database-health/refresh": ADMINS,
    "/database-health/statements": ADMINS,
    "/registration-keys/create-form": ADMINS,
    "/scheduler": ADMINS,
    "/settings": ADMINS,
    "/settings/alerts": ADMINS,
    "/settings/api-activity": ADMINS,
    "/settings/components": ADMINS,
    "/settings/defaults": ADMINS,
    "/settings/logo-demo": ADMINS,
    "/settings/notifications": ADMINS,
    "/settings/registration-keys": ADMINS,
    "/settings/scripts": ADMINS,
    "/settings/scripts/new": ADMINS,
    "/settings/secrets": ADMINS,
    "/settings/secrets/new": ADMINS,
    "/settings/users": ADMINS,
    "/settings/users/create-form": ADMINS,
    "/settings/users/partials/table": ADMINS,
    "/summary-reports/new": EDITORS,
}


def _api_paths() -> dict[str, str]:
    """The JSON API's paths among the run's pages: a browser's session opens none of them."""
    source = os.environ.get("SMOKE_BROWSER_PAGES_FILE", "")
    listed = Path(source).read_text(encoding="utf-8").splitlines() if source else []
    return {
        path: "the JSON API takes a token, never a browser's session"
        for path in listed
        if path.startswith("/api/")
    }


# Pages the smoke does not visit, each with the reason (shown in every run).
SKIP_PAGES: dict[str, str] = {
    **_api_paths(),
    "/": "sends everyone on, to the sign-in page or the dashboard: both are judged",
    "/logout": "ends the session the other pages use",
    "/setup": "the first run's page: 404 once a user exists",
}

FORWARDS_SIGNED_IN: dict[str, str] = {
    "/login": "sends a signed-in person to the dashboard",
}

# What htmx swaps into a page, not whole pages.
FRAGMENTS: dict[str, str] = {
    "/alerting/outside-watch": "the outside watch panel",
    "/alerting/platform-alerts/new": "the new platform alert panel",
    "/alerting/starter-alerts": "the missing alerts panel",
    "/alerts/create-form": "the new-alert panel",
    "/checks/assignment-mode-selector": "the check form's agents field",
    "/checks/retry-room": "the check form's line on its retries",
    "/checks/create-form": "the new-check panel",
    "/checks/detail/empty": "the dashboard's empty check panel",
    "/database-health/chart-data": "the growth chart's figures",
    "/database-health/refresh": "the Database Health page's figures",
    "/database-health/statements": "the slowest statements",
    "/heartbeat-groups/new": "the new-heartbeat-group panel",
    "/heartbeats/new": "the new-heartbeat panel",
    "/heartbeats/schedule-preview": "the heartbeat form's next five times",
    "/internal/summary": "the dashboard's figures",
    "/jobs/create-form": "the new-job panel",
    "/jobs/partials/table": "the jobs table",
    "/maintenance-windows/new": "the new-window panel",
    "/notification-providers/create-form": "the new-provider panel",
    "/outages/partials/list": "the outages list",
    "/profile": "the My Account panel",
    "/profile/activity": "the My Account panel's activity",
    "/registration-keys/create-form": "the new-key panel",
    "/settings/scripts/new": "the new-script panel",
    "/settings/secrets/new": "the new-secret panel",
    "/settings/users/create-form": "the new-user panel",
    "/settings/users/partials/table": "the users table",
    "/status-pages/create-form": "the new-status-page panel",
    "/summary-reports/new": "the new-report panel",
}

AXE_FAIL_IMPACTS: set[str] = {"serious", "critical"}


def sign_in(page: Page, user: str, password: str) -> None:
    page.goto("/login")
    page.get_by_label("Username").fill(user)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("button", name="Logout")).to_be_visible()


def _rest(page: Page) -> None:
    """Wait until the page is loaded and waits for nothing it asked."""
    page.wait_for_load_state("networkidle")
    page.wait_for_function("() => !document.querySelector('.htmx-request')")


def _leave(page: Page) -> None:
    """Leave a page at rest, and at once: one that asks the server again by itself every
    few seconds would go on asking while a slow next page is on its way, and what it had
    asked for then would be cut off."""
    _rest(page)
    page.goto("about:blank")


@pytest.mark.parametrize("role", ROLES)
def test_every_sidebar_link_opens_its_page(
    role: str, page_as: Callable[[str], Page]
) -> None:
    page = page_as(role)
    page.goto("/dashboard")
    sidebar = page.get_by_role("navigation", name="Main")
    offered = sidebar.get_by_role("link").evaluate_all(
        "links => links.map(link => link.getAttribute('href'))"
    )
    assert "/dashboard" in offered
    for path in offered:
        _leave(page)
        page.goto(path)
        expect(page).to_have_url(re.compile(re.escape(path) + "$"))


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_an_admin_page_says_why_it_does_not_open(
    role: str, page_as: Callable[[str], Page]
) -> None:
    page = page_as(role)
    page.goto("/settings")
    expect(page).to_have_url(re.compile(r"/dashboard\?"))
    expect(page.get_by_text("That page is for administrators.")).to_be_visible()


# --- A private status page, made by an editor and deleted again -------------------------------------
PRIVATE_NAME = "Browser smoke private page"
PRIVATE_PATH = "/status/browser-smoke-private-page"


def _row(page: Page) -> Locator:
    # By its address, which only this suite's page has: a person's page is never matched.
    return page.get_by_role("row").filter(
        has=page.get_by_role("link", name=PRIVATE_PATH, exact=True)
    )


def _delete_private_page(editor: Page) -> None:
    """The editor's own way: Delete, then the click that confirms it; the page reloads when done."""
    delete = _row(editor).get_by_role("button", name="Delete")
    delete.click()
    with editor.expect_event("load", timeout=60_000):
        delete.click()
    expect(_row(editor)).to_have_count(0)


def _remove_what_is_left(editor: Page) -> None:
    editor.goto("/status-pages")
    if _row(editor).count():
        _delete_private_page(editor)


@pytest.fixture
def private_page(page_as: Callable[[str], Page]) -> Iterator[Page]:
    """The editor's browser on the list, with their private page in it."""
    editor = page_as("editor")
    _remove_what_is_left(editor)
    try:
        editor.get_by_role("button", name="New Status Page").click()
        editor.get_by_label("Name").fill(PRIVATE_NAME)
        editor.get_by_label("Slug").fill(PRIVATE_PATH.rpartition("/")[2])
        editor.get_by_label("Make this status page publicly accessible").uncheck()
        # The list reloads itself with the new page in it.
        with editor.expect_event("load"):
            editor.get_by_role("button", name="Create Status Page").click()
        expect(editor.get_by_role("dialog")).to_have_count(0)
        expect(_row(editor)).to_contain_text("Private")
        yield editor
    finally:
        _remove_what_is_left(editor)


def test_a_private_status_page_opens_for_who_may_see_it(
    private_page: Page, page_as: Callable[[str], Page], anon_page: Page
) -> None:
    for reader in (private_page, page_as("viewer")):
        for link in (
            PRIVATE_NAME,
            PRIVATE_PATH,
            "View private page (signed-in users only)",
        ):
            reader.goto("/status-pages")
            with reader.context.expect_page() as opening:
                _row(reader).get_by_role("link", name=link, exact=True).click()
            opened = opening.value
            expect(opened).to_have_url(re.compile(PRIVATE_PATH + "$"))
            expect(opened.get_by_role("heading", name=PRIVATE_NAME)).to_be_visible()
            opened.wait_for_load_state()  # left half loaded, its files count as failed
            opened.close()

    anon_page.goto(PRIVATE_PATH)
    expect(anon_page).to_have_url(re.compile(r"/login\?"))
    expect(anon_page.get_by_text(PRIVATE_NAME)).to_have_count(0)

    private_page.goto("/status-pages")
    _delete_private_page(private_page)


# --- The pages people work in, read only -----------------------------------------------------------
def test_the_scheduler_shows_each_jobs_average_and_next_run(
    page_as: Callable[[str], Page],
) -> None:
    page = page_as("admin")
    page.goto("/scheduler")
    rows = page.get_by_role("row").filter(has_text=re.compile(r"\d+ runs"))
    expect(rows.first).to_be_visible()
    ran = 0
    for text in rows.all_inner_texts():
        if re.search(r"\b0 runs", text):
            continue
        ran += 1
        assert re.search(r"avg [\d.,<]", text), f"no average: {text!r}"
        assert re.search(r"\bin \d+ \w+|\bnow\b|Running|Disabled", text), (
            f"no next run: {text!r}"
        )
    assert ran, "no job has run"


def _first_check(page: Page) -> tuple[Locator, str]:
    page.goto("/dashboard")
    name = page.locator("[data-check-id]").get_by_role("heading").first
    expect(name).to_be_visible()
    return name, name.inner_text().strip()


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_a_check_opens_its_panel_and_shows_another_range(
    role: str, page_as: Callable[[str], Page]
) -> None:
    page = page_as(role)
    row, name = _first_check(page)
    row.click()
    panel = page.locator("#check-detail-panel")
    expect(panel.get_by_role("heading", name=name, exact=True)).to_be_visible()
    for hours in ("8", "24"):
        with page.expect_response(lambda got: "/check/" in got.url):
            panel.get_by_label("Range:").select_option(hours)
        expect(panel.get_by_label("Range:")).to_have_value(hours)
    expect(panel.get_by_role("heading", name=name, exact=True)).to_be_visible()


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_a_search_finds_a_check_by_its_name(
    role: str, page_as: Callable[[str], Page]
) -> None:
    page = page_as(role)
    _, name = _first_check(page)
    search = page.get_by_label("Search")
    search.fill(name)
    search.press("Enter")
    expect(page).to_have_url(re.compile(r"[?&]search="))
    found = page.locator("[data-check-id]").get_by_role("heading")
    expect(found.filter(has_text=name).first).to_be_visible()
    shown = found.all_inner_texts()
    assert shown and len(shown) <= 50


def test_a_checks_dependents_open_for_an_editor_and_not_for_a_viewer(
    page_as: Callable[[str], Page],
) -> None:
    """Read and closed again: nothing is saved."""
    manage = re.compile(r"^(Manage|Add) dependents")
    editor = page_as("editor")
    editor.goto("/dashboard?check_type=http")
    row = editor.locator("[data-check-id]").get_by_role("heading").first
    name = row.inner_text().strip()
    row.click()
    chain = editor.locator("#check-detail-panel").get_by_role("button", name=manage)
    chain.click()
    dialog = editor.get_by_role("dialog")
    expect(dialog.get_by_text(f"Dependents of {name}", exact=True)).to_be_visible()
    expect(
        dialog.get_by_text("What depends on them is suppressed too.")
    ).to_be_visible()
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_have_count(0)

    viewer = page_as("viewer")
    viewer.goto("/dashboard?check_type=http")
    viewer.locator("[data-check-id]").get_by_role("heading").first.click()
    panel = viewer.locator("#check-detail-panel")
    expect(panel.get_by_role("heading", name=name, exact=True)).to_be_visible()
    expect(panel.get_by_role("button", name=manage)).to_have_count(0)


def test_ticking_a_check_selects_it_and_opens_nothing(
    page_as: Callable[[str], Page],
) -> None:
    page = page_as("editor")
    _first_check(page)
    page.get_by_role("button", name="Toggle selection mode").click()
    box = page.locator("[data-check-id]").get_by_role("checkbox").first
    box.check()
    expect(page.get_by_text("1 selected")).to_be_visible()
    # Nothing was asked of the server: the panel still says no check is chosen.
    expect(page.locator("#check-detail-v2-content")).to_have_count(0)


def test_a_panel_closes_every_way_it_offers(page_as: Callable[[str], Page]) -> None:
    page = page_as("editor")
    page.goto("/status-pages")
    panel = page.get_by_role("dialog")
    for close in (
        lambda: page.keyboard.press("Escape"),
        lambda: panel.get_by_role("button", name="Cancel").click(),
        lambda: panel.get_by_role("button", name="Close panel").click(),
        # The backdrop, left of the pane.
        lambda: page.mouse.click(5, 5),
    ):
        page.get_by_role("button", name="New Status Page").click()
        expect(panel.get_by_label("Name")).to_be_visible()
        close()
        expect(panel).to_have_count(0)


@pytest.mark.parametrize(
    ("check_type", "asked"),
    [("http", "What the assertion is about"), ("json", "JSONata query")],
)
def test_a_check_forms_assertions_are_added_and_removed(
    check_type: str, asked: str, page_as: Callable[[str], Page]
) -> None:
    """Filled in and closed again: nothing is saved."""
    page = page_as("editor")
    page.goto("/dashboard")
    page.get_by_role("button", name="New Check").click()
    panel = page.get_by_role("dialog")
    panel.get_by_label("Check Type").select_option(check_type)
    rows = panel.get_by_label(asked)
    expect(rows).to_have_count(0)

    add = panel.get_by_role("button", name="Add assertion")
    add.click()
    expect(rows).to_be_focused()
    add.click()
    expect(rows).to_have_count(2)
    panel.get_by_role("button", name="Remove assertion").first.click()
    expect(rows).to_have_count(1)

    # Another type shows none of them.
    panel.get_by_label("Check Type").select_option("ping")
    expect(rows).to_be_hidden()
    panel.get_by_role("button", name="Cancel").click()
    expect(panel).to_have_count(0)


# --- An agent, its jobs and its key -----------------------------------------------------------------
def test_an_agents_actions_load_its_page_again(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    page = page_as("editor")
    for action, state in (
        ("Pause", "Paused"),
        ("Resume", "Active"),
        ("Disable", "Disabled"),
        ("Enable", "Active"),
    ):
        panel = edit_agent(page)
        with reloads(page):
            confirm(panel.get_by_role("button", name=action, exact=True))
        expect(agent_card(page).get_by_text(state, exact=True).first).to_be_visible()


def test_a_button_shows_that_it_works_and_takes_no_second_click(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    """While the answer is on its way, held here for as long as it is looked at: a
    form's Save, and a button that asks twice."""
    page = page_as("editor")
    for wanted in ("Save Changes", "Pause", "Resume"):
        panel = edit_agent(page)
        button = panel.get_by_role("button", name=wanted, exact=True)
        held: list[Route] = []
        page.route(re.compile(own_agent.id), held.append)
        if wanted == "Save Changes":
            button.click()
        else:
            confirm(button)
        expect(button.locator(".btn-busy-only")).to_be_visible()
        expect(button.locator(".btn-idle-only")).to_be_hidden()
        button.click(force=True)
        assert len(held) == 1
        with reloads(page):
            held[0].continue_()
        page.unroute_all()


def test_an_agents_tags_are_pills_that_come_and_go(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    page = page_as("editor")
    tag = f"{MADE}-tag"
    panel = edit_agent(page)
    typed = panel.get_by_placeholder("Type and press Enter...")
    for each in (tag, f"{MADE}-other"):
        typed.fill(each)
        typed.press("Enter")
    pills = panel.locator("#agent-tags-container > *")
    expect(pills).to_have_text([tag, f"{MADE}-other"])
    pills.nth(1).get_by_role("button").click()
    expect(pills).to_have_text([tag])
    with reloads(page):
        panel.get_by_role("button", name="Save Changes").click()

    panel = edit_agent(page)
    pills = panel.locator("#agent-tags-container > *")
    expect(pills).to_have_text([tag])
    pills.get_by_role("button").click()
    with reloads(page):
        panel.get_by_role("button", name="Save Changes").click()
    expect(agent_card(page).get_by_text(tag)).to_have_count(0)


def _new_scan(page: Page, agent: OwnAgent) -> Locator:
    """The row of a scan the editor asked the suite's agent for."""
    page.goto(f"/jobs?agent_id={agent.id}")
    rows = page.locator("[id^=job-row-]")
    before = rows.count()
    page.get_by_role("button", name="New Job").click()
    panel = page.get_by_role("dialog")
    panel.get_by_label("Job Type").select_option("network_scan")
    panel.get_by_label("Subnet").fill("192.0.2.0/28")
    panel.get_by_label("Agent", exact=False).first.select_option(agent.id)
    with reloads(page):
        panel.get_by_role("button", name="Create Job").click()
    expect(rows).to_have_count(before + 1)
    return rows.first


def _delete_job(page: Page, row: Locator) -> None:
    left = page.locator("[id^=job-row-]").count() - 1
    row.click()
    with reloads(page):
        confirm(page.get_by_role("dialog").get_by_role("button", name="Delete Job"))
    expect(page.locator("[id^=job-row-]")).to_have_count(left)


def test_a_job_is_cancelled_and_deleted_and_the_page_loads_again(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    page = page_as("editor")
    row = _new_scan(page, own_agent)
    row.click()
    with reloads(page):
        confirm(page.get_by_role("dialog").get_by_role("button", name="Cancel Job"))
    expect(row).to_contain_text(re.compile("cancelled", re.IGNORECASE))
    _delete_job(page, row)


def test_a_check_is_made_from_what_a_scan_found(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    page = page_as("editor")
    row = _new_scan(page, own_agent)
    own_agent.run_scan(
        [
            {"ip": NOWHERE, "responds_to_ping": True, "open_ports": [443, 22]},
            {"ip": "192.0.2.2", "responds_to_ping": True, "open_ports": []},
        ]
    )
    _rest(page)
    page.reload()
    row.click()
    panel = page.get_by_role("dialog")

    hosts = panel.locator("#discovered-hosts-list > .host-row")
    expect(hosts).to_contain_text(["192.0.2.2", NOWHERE])
    panel.get_by_title("Sort by IP address").click()
    expect(hosts).to_contain_text([NOWHERE, "192.0.2.2"])

    typed = panel.get_by_placeholder("e.g., production, monitoring")
    pills = panel.locator("#bulk-tags-container > *")
    typed.fill(MADE)
    typed.press("Enter")
    typed.fill("not-this-one")
    panel.get_by_title("Add tag").click()
    expect(pills).to_have_text([MADE, "not-this-one"])
    pills.nth(1).get_by_role("button").click()
    expect(pills).to_have_text([MADE])

    panel.locator("#default_interval").fill("3600")
    make = panel.get_by_title("Create HTTP check for port 443")
    make.click()
    expect(page.get_by_text(re.compile(r"^Check '.+' created$"))).to_be_visible()
    # It says so on the button too, which takes no second click.
    expect(panel.get_by_title("Check created")).to_be_visible()

    checks = own_checks(page, own_agent)
    expect(checks).to_have_count(1)
    expect(checks).to_contain_text(MADE)
    name = checks.get_by_role("heading").inner_text().strip()
    detail = open_check(page, own_agent, name)
    with reloads(page):
        confirm(detail.get_by_role("button", name="Delete"))
    page.goto(f"/jobs?agent_id={own_agent.id}")
    _delete_job(page, row)


def test_a_revoked_registration_key_leaves_the_list(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    """The key the suite's agent registered with, which nothing uses any more."""
    page = page_as("admin")
    expect(key_card(page)).to_have_count(1)
    revoke_key(page)


# --- A check, its form and its panel ----------------------------------------------------------------
def test_a_checks_switch_draws_its_panel_again(
    own_check: tuple[Page, str], own_agent: OwnAgent
) -> None:
    page, name = own_check
    panel = open_check(page, own_agent, name)
    for said, then in (("Disable", "Enable"), ("Enable", "Disable")):
        panel.get_by_role("switch", name=f"{said} check").click()
        expect(panel.get_by_role("switch", name=f"{then} check")).to_be_visible()


def test_a_check_form_saves_all_it_holds_and_shows_it_again(
    own_check: tuple[Page, str], own_agent: OwnAgent
) -> None:
    page, name = own_check
    settings = {
        "Headers": "X-Smoke: one",
        "Expected Status": "200, 401, 3xx",
        "Connect to": f"{NOWHERE}:8443",
        "Degraded Over (ms)": "900",
        "Down Over (ms)": "4000",
        "Resend Notification After": "7",
    }
    edit = open_check(page, own_agent, name).get_by_role("button", name="Edit")
    edit.click()
    form = page.get_by_role("dialog")
    form.locator("[data-toggle-advanced-settings]").click()
    for label, value in settings.items():
        form.get_by_label(label, exact=True).fill(value)
    form.get_by_label("Keep Failed Answers").check()
    with reloads(page):
        form.get_by_role("button", name="Update Check").click()

    open_check(page, own_agent, name).get_by_role("button", name="Edit").click()
    form.locator("[data-toggle-advanced-settings]").click()
    for label, value in settings.items():
        expect(form.get_by_label(label, exact=True)).to_have_value(value)
    expect(form.get_by_label("Keep Failed Answers")).to_be_checked()
    expect(form.locator("#tags-container > *")).to_have_text([MADE])
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_have_count(0)


def _writes(page: Page) -> list[str]:
    """What the page asks the server to change, from now on."""
    sent: list[str] = []
    page.on(
        "request",
        lambda asked: (
            sent.append(f"{asked.method} {asked.url}")
            if asked.method != "GET"
            else None
        ),
    )
    return sent


def test_a_check_forms_own_buttons_send_nothing(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    page = page_as("editor")
    form = new_check(page, own_agent, "typed")
    sent = _writes(page)
    form.get_by_title("Auto-generate display name").click()
    expect(form.get_by_label("Display Name")).to_have_value("http_192_0_2_10")
    pills = form.locator("#tags-container > *")
    typed = form.get_by_placeholder("Type a tag")
    typed.fill("one")
    typed.press("Enter")
    typed.fill("two")
    form.get_by_role("button", name="Add", exact=True).click()
    expect(pills).to_have_text(["one", "two"])
    pills.first.get_by_role("button").click()
    expect(pills).to_have_text(["two"])
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_have_count(0)
    assert sent == []


def test_enter_in_a_form_is_never_its_cancel_nor_its_helper(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    """Enter presses a form's first submit button. Each form here is left with a field
    the browser asks for, so nothing is saved."""
    page = page_as("editor")
    form = new_check(page, own_agent, "typed", Target="")
    name = form.get_by_label("Display Name")
    name.press("Enter")
    expect(form.get_by_label("Target", exact=True)).to_be_focused()
    expect(name).to_have_value("typed")
    page.keyboard.press("Escape")

    page.get_by_role("button", name="New Heartbeat").click()
    name = form.get_by_label("Name", exact=True)
    name.fill("typed")
    period = form.get_by_role("spinbutton").first
    period.fill("")
    name.press("Enter")
    expect(period).to_be_focused()
    expect(name).to_have_value("typed")


@pytest.mark.parametrize(
    ("url", "button"),
    [("/dashboard", "New Heartbeat"), ("/heartbeat-groups", "New Group")],
)
def test_a_schedule_shows_its_next_times_as_it_is_typed(
    page_as: Callable[[str], Page], url: str, button: str
) -> None:
    """The form of a heartbeat, and that of a group, asks for the fields of the choice
    made alone. Nothing is saved."""
    page = page_as("editor")
    page.goto(url)
    page.get_by_role("button", name=button).click()
    form = page.get_by_role("dialog")
    every = form.get_by_label("Runs every", exact=True)
    cron = form.get_by_label("Cron line", exact=True)
    timer = form.get_by_label("OnCalendar lines", exact=True)
    times = form.locator("#heartbeat-next-times li")
    expect(every).to_be_visible()
    expect(cron).to_be_disabled()

    form.get_by_role("radio", name="By a cron line").check()
    expect(every).to_be_disabled()
    form.get_by_label("Time zone of the job's machine").fill("Asia/Kolkata")
    cron.fill("30 2 * * *")
    expect(times).to_have_count(5)
    expect(times.first).to_contain_text("02:30 (UTC+05:30)")
    cron.fill("30 2 * *")
    expect(form.get_by_text("a cron line has five fields")).to_be_visible()

    form.get_by_role("radio", name="By a systemd timer").check()
    expect(cron).to_be_disabled()
    timer.fill("Mon..Fri 02:00\nSat 04:00")
    expect(times).to_have_count(5)

    form.get_by_role("radio", name="Every so often").check()
    expect(timer).to_be_hidden()
    expect(times.first).to_be_hidden()
    expect(every).to_be_enabled()


# Fields that find, filter or add within a form, which Enter saves nothing of.


def test_enter_in_the_dependents_filters_applies_them_and_saves_nothing(
    own_check: tuple[Page, str], own_agent: OwnAgent
) -> None:
    page, name = own_check
    detail = open_check(page, own_agent, name)
    detail.get_by_role("button", name="Add dependents").click()
    panel = page.get_by_role("dialog")
    sent = _writes(page)
    for field, value in (("Tag equals…", f"{MADE}-none"), ("Search name", "none-such")):
        typed = panel.get_by_placeholder(field)
        asked = "tags" if field.startswith("Tag") else "search"
        typed.fill(value)
        with page.expect_response(lambda r, a=asked, v=value: f"{a}={v}" in r.url):
            typed.press("Enter")
        expect(panel.get_by_placeholder(field)).to_have_value(value)
        expect(
            panel.get_by_text("No checks match the current filters.")
        ).to_be_visible()
    _rest(page)
    assert sent == []
    panel.get_by_role("button", name="Cancel").click()
    expect(panel).to_have_count(0)


def test_enter_in_a_maintenance_windows_finders_saves_nothing(
    own_check: tuple[Page, str], own_agent: OwnAgent
) -> None:
    """All that the form needs is filled in, so only Enter's own handling keeps it. What
    it would send reaches no server."""
    page, name = own_check
    # A list of more than eight has a field to find in it: the check's tags make one.
    open_check(page, own_agent, name).get_by_role("button", name="Edit").click()
    edit = page.get_by_role("dialog")
    for n in range(9):
        edit.get_by_placeholder("Type a tag").fill(f"{MADE}-{n}")
        edit.get_by_placeholder("Type a tag").press("Enter")
    with reloads(page):
        edit.get_by_role("button", name="Update Check").click()
    page.goto("/maintenance-windows")
    page.get_by_role("button", name="New Window").click()
    form = page.get_by_role("dialog")
    form.get_by_label("Name", exact=True).fill(f"{MADE}-window")
    form.get_by_label("Ends", exact=True).fill(
        f"{datetime.now(UTC) + timedelta(days=2):%Y-%m-%dT%H:%M}"
    )
    form.get_by_role("checkbox", name=name).check()
    finders = form.get_by_role("searchbox")
    expect(finders.first).to_be_visible()
    sent = _writes(page)
    page.route(
        "**/maintenance-windows**",
        lambda route: (
            route.continue_() if route.request.method == "GET" else route.abort()
        ),
    )
    for finder in finders.all():
        finder.fill("none-such")
        finder.press("Enter")
    _rest(page)
    page.unroute_all()
    assert sent == []
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_have_count(0)


def test_enter_in_an_agent_selectors_tag_adds_it_and_saves_nothing(
    own_agent: OwnAgent, page_as: Callable[[str], Page]
) -> None:
    page = page_as("editor")
    form = new_check(page, own_agent, "typed")
    form.get_by_label("Assignment Mode").select_option("replicate")
    sent = _writes(page)
    typed = form.get_by_placeholder("Type tag name")
    typed.fill(f"{MADE}-tag")
    typed.press("Enter")
    expect(form.locator("#selector-tags-container > *")).to_have_text([f"{MADE}-tag"])
    # In a field of many lines Enter is a new line.
    form.locator("[data-toggle-advanced-settings]").click()
    headers = form.get_by_label("Headers", exact=True)
    headers.fill("X-Smoke: one")
    headers.press("End")
    headers.press("Enter")
    expect(headers).to_have_value("X-Smoke: one\n")
    _rest(page)
    assert sent == []
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_have_count(0)


# Every panel of a page a person fills in, by the button that opens it.
PANELS: tuple[tuple[str, str], ...] = (
    ("/alerting", "New"),
    ("/dashboard", "New Check"),
    ("/dashboard", "New Heartbeat"),
    ("/jobs", "New Job"),
    ("/maintenance-windows", "New Window"),
    ("/summary-reports", "New Report"),
    ("/settings/alerts", "New Alert"),
    ("/settings/notifications", "Add Notification"),
    ("/settings/registration-keys", "New Registration Key"),
    ("/settings/scripts", "New Script"),
    ("/settings/secrets", "New Secret"),
    ("/settings/users", "Create User"),
    ("/status-pages", "New Status Page"),
)


def test_no_panels_cancel_sends_its_form(page_as: Callable[[str], Page]) -> None:
    page = page_as("admin")
    sent = _writes(page)
    panel = page.get_by_role("dialog")
    for path, opener in PANELS:
        page.goto(path)
        page.get_by_role("button", name=opener, exact=True).first.click()
        if opener == "Add Notification":  # its buttons come with the type
            panel.get_by_label("Notification Type").select_option("webhook")
        cancel = panel.get_by_role("button", name="Cancel")
        cancel.click()
        expect(panel).to_have_count(0)
    assert sent == []


def test_a_bulk_change_is_applied_and_its_cancel_sends_nothing(
    own_check: tuple[Page, str], own_agent: OwnAgent
) -> None:
    page, name = own_check
    sent = _writes(page)
    for button in ("Cancel", "Apply Changes"):
        rows = own_checks(page, own_agent)
        page.get_by_role("button", name="Toggle selection mode").click()
        rows.get_by_role("checkbox").check()
        page.get_by_role("button", name="Modify selected checks").click()
        change = page.locator("#modify-panel")
        change.get_by_label("Interval (s)").fill("7200")
        if button == "Cancel":
            change.get_by_role("button", name=button).click()
            expect(change).to_be_hidden()
            assert sent == []
        else:
            with reloads(page):
                change.get_by_role("button", name=button).click()
    expect(open_check(page, own_agent, name).get_by_text("7200s")).to_be_visible()


def test_the_dashboards_filters_narrow_the_list_and_name_themselves(
    own_check: tuple[Page, str], own_agent: OwnAgent
) -> None:
    page, name = own_check
    for asked, value in (
        ("agent_id", own_agent.id),
        ("tags", MADE),
        ("check_type", "http"),
        ("status", "unknown"),
    ):
        page.locator(f"#filter-{asked}").select_option(value)
        expect(page).to_have_url(re.compile(rf"[?&]{asked}={re.escape(value)}(&|$)"))
        _rest(page)
    rows = page.locator("[data-check-id]").get_by_role("heading")
    expect(rows).to_have_text([name])
    page.locator("#filter-status").select_option("down")
    expect(rows).to_have_count(0)


# --- A status page's editor -------------------------------------------------------------------------
def _manage(page: Page) -> str:
    page.goto("/status-pages")
    _row(page).get_by_title("Manage Items").click()
    expect(page.get_by_role("heading", name="Dashboard Layout")).to_be_visible()
    return page.url


@contextmanager
def _saves(page: Page) -> Iterator[None]:
    """One edit saved and the list drawn again: a later one is judged on that list."""
    with page.expect_response(lambda got: got.request.method == "PATCH") as saved:
        yield
    assert saved.value.ok, f"the edit was answered {saved.value.status}"
    _rest(page)


def _add_group(page: Page, kind: str) -> None:
    """Add a group, and keep the name its open rename offers."""
    items = page.locator("#dashboard-items > .dashboard-item")
    before = items.count()
    page.get_by_role("button", name=kind).click()
    expect(items).to_have_count(before + 1, timeout=SLOW_LIST_MS)
    renamed = items.last.locator("input.w-48")
    expect(renamed).to_be_focused()
    renamed.press("Escape")


def test_a_dynamic_group_is_filtered_and_sorted_in_the_editor(
    own_check: tuple[Page, str], private_page: Page
) -> None:
    _, name = own_check
    page = private_page
    _manage(page)
    _add_group(page, "Dynamic Group")
    group = page.locator("#dashboard-items > .dashboard-item").first
    with _saves(page):
        group.get_by_placeholder("Tags", exact=True).fill(MADE)
    expect(group.get_by_text("Matching: 1 checks")).to_be_visible()
    expect(group.get_by_text(name, exact=True)).to_be_visible()
    with _saves(page):
        group.get_by_placeholder("Without tags").fill(MADE)
    expect(group.get_by_text("No checks match current filters")).to_be_visible()
    with _saves(page):
        group.get_by_placeholder("Without tags").fill("")
    expect(group.get_by_text("Matching: 1 checks")).to_be_visible()
    with _saves(page):
        group.get_by_label("Filter by type").select_option("http")
    expect(group.get_by_text("Matching: 1 checks")).to_be_visible()

    # Each click turns the order round, and the button says what the next one does.
    for shown in ("Sort by Name (A-Z)", "Sort by Name (Z-A)"):
        with _saves(page):
            group.get_by_title(shown).click()
    expect(group.get_by_title("Sort by Name (A-Z)")).to_be_visible()
    _rest(page)
    page.reload()
    expect(group.get_by_label("Filter by type")).to_have_value("http")
    expect(group.get_by_placeholder("Tags", exact=True)).to_have_value(MADE)


def test_a_status_pages_own_filter_holds_for_its_dynamic_groups(
    own_check: tuple[Page, str], own_agent: OwnAgent, private_page: Page
) -> None:
    _, name = own_check
    page = private_page
    _manage(page)
    _add_group(page, "Dynamic Group")
    page.get_by_role("button", name="Settings", exact=True).click()
    form = page.get_by_role("dialog")
    form.get_by_label("Checks of the agent").select_option(own_agent.id)
    form.get_by_label("Checks with any of the tags").fill(MADE)
    with reloads(page):
        form.get_by_role("button", name="Update Status Page").click()

    _manage(page)
    expect(page.get_by_text("Dynamic groups show only checks")).to_be_visible()
    group = page.locator("#dashboard-items > .dashboard-item").first
    expect(group.get_by_text("Matching: 1 checks")).to_be_visible()
    page.goto(PRIVATE_PATH)
    expect(page.get_by_text(name, exact=True).first).to_be_visible()
    # Nothing ran the one check it shows.
    expect(page.get_by_text("No recent results for 1 service")).to_be_visible()


def test_a_check_is_put_on_a_page_and_taken_off(
    own_check: tuple[Page, str], own_agent: OwnAgent, private_page: Page
) -> None:
    _, name = own_check
    page = private_page
    _manage(page)
    page.locator("#filter-agent").select_option(own_agent.id)
    offered = page.locator("#available-checks-list .available-check")
    expect(offered).to_have_count(1)
    offered.get_by_title("Add to dashboard").click()
    items = page.locator("#dashboard-items > .dashboard-item")
    expect(items).to_contain_text([name])
    expect(offered.get_by_title("Already on dashboard")).to_be_visible()
    items.hover()
    confirm(items.get_by_role("button", name="Delete"))
    expect(page.get_by_text("No checks added yet")).to_be_visible()
    expect(offered.get_by_title("Add to dashboard")).to_be_visible()


def test_a_delete_from_an_older_page_changes_nothing_and_draws_the_page_again(
    private_page: Page, browser: Browser, auth_state: Callable[[str], str]
) -> None:
    """The page moved on in another tab, so the item at that place may be another. The
    refusal is meant, and is all the browser may report."""
    address = _manage(private_page)
    _add_group(private_page, "Container Group")
    reported: list[str] = []
    with signed_in(browser, auth_state("editor")) as older:
        older.goto(address)
        items = older.locator("#dashboard-items > .dashboard-item")
        expect(items).to_have_count(1)
        older.on(
            "console",
            lambda said: reported.append(said.text) if said.type == "error" else None,
        )
        older.on("pageerror", lambda error: reported.append(str(error)))
        _add_group(private_page, "Dynamic Group")

        items.hover()
        with older.expect_response(lambda got: got.request.method == "DELETE") as sent:
            confirm(items.get_by_role("button", name="Delete"))
        assert sent.value.status == 409
        expect(items).to_have_count(2)
    assert all("409" in each for each in reported), reported


@contextmanager
def _editing(
    browser: Browser, state: str, address: str, *kinds: str
) -> Iterator[tuple[Page, list[str]]]:
    """The editor on a page with a group of each of `kinds`, and the edits they send.
    No watch judges it: an edit made on a list since drawn again is refused, and that
    is what these journeys mean to meet."""
    with signed_in(browser, state) as page:
        page.goto(address)
        for kind in kinds:
            _add_group(page, kind)
        _rest(page)
        sent: list[str] = []
        page.on(
            "request",
            lambda asked: (
                sent.append(f"{asked.method} {asked.url}")
                if asked.method in ("POST", "PATCH", "DELETE")
                else None
            ),
        )
        yield page, sent


def _groups(page: Page) -> Locator:
    return page.locator("#dashboard-items > .dashboard-item")


def test_filters_typed_in_two_groups_at_once_are_saved_or_told_of(
    private_page: Page, browser: Browser, auth_state: Callable[[str], str]
) -> None:
    address = _manage(private_page)
    with _editing(
        browser, auth_state("editor"), address, "Dynamic Group", "Dynamic Group"
    ) as (page, _):
        first, second = (
            _groups(page).nth(at).get_by_placeholder("Tags", exact=True)
            for at in (0, 1)
        )
        first.fill("typed-first")
        second.fill("typed-second")
        told = page.get_by_text(re.compile("Try again|Enter it again|try again"))
        page.wait_for_timeout(1_000)
        _rest(page)
        was_told = told.count() > 0
        page.goto(address)
        expect(first).to_have_value("typed-first")
        assert second.input_value() == "typed-second" or was_told


def test_what_is_typed_is_saved_before_a_check_is_added(
    own_agent: OwnAgent,
    own_check: tuple[Page, str],
    private_page: Page,
    browser: Browser,
    auth_state: Callable[[str], str],
) -> None:
    address = _manage(private_page)
    with _editing(browser, auth_state("editor"), address, "Dynamic Group") as (page, _):
        page.locator("#filter-agent").select_option(own_agent.id)
        offered = page.locator("#available-checks-list .available-check")
        expect(offered).to_have_count(1)
        typed = _groups(page).first.get_by_placeholder("Tags", exact=True)
        typed.fill("typed-before")
        offered.get_by_title("Add to dashboard").click()
        page.wait_for_timeout(1_000)
        _rest(page)
        page.goto(address)
        expect(typed).to_have_value("typed-before")


def test_a_name_lost_to_a_list_drawn_again_is_told_of(
    private_page: Page, browser: Browser, auth_state: Callable[[str], str]
) -> None:
    address = _manage(private_page)
    with _editing(browser, auth_state("editor"), address, "Container Group") as (
        page,
        _,
    ):
        # An edit of another tab draws the list again while a name is being typed.
        group = _groups(page).first
        group.hover()
        group.locator(".rename-group-btn").click()
        renamed = group.locator("input.w-48")
        renamed.fill("Half a na")
        page.evaluate(
            """() => {
                const list = document.getElementById('dashboard-items');
                htmx.ajax('GET', list.dataset.itemsUrl, {
                    source: list, target: '#dashboard-items', swap: 'innerHTML',
                });
            }"""
        )
        expect(
            page.get_by_text("before your group name change was saved")
        ).to_be_visible()


def _drag(page: Page, handle: Locator, to: Locator, below: int = 0) -> None:
    """Take `handle` to the middle of what is in sight of `to`, or to `below` pixels under
    it: a group that lists every check of a large install is many screens tall."""
    # It scrolls to the handle where that is out of sight, so what is where is asked after it.
    handle.hover()
    box, view = to.bounding_box(), page.viewport_size
    assert box
    assert view
    page.mouse.down()
    in_sight = min(box["height"], view["height"] - box["y"])
    x, y = box["x"] + box["width"] / 4, box["y"] + in_sight / 2 + below
    page.mouse.move(x, y - 4, steps=8)
    page.mouse.move(x, y, steps=4)
    page.mouse.up()
    page.wait_for_timeout(500)


def test_an_item_dropped_in_its_place_sends_nothing_and_one_moved_is_saved(
    private_page: Page, browser: Browser, auth_state: Callable[[str], str]
) -> None:
    address = _manage(private_page)
    with _editing(
        browser, auth_state("editor"), address, "Container Group", "Dynamic Group"
    ) as (page, sent):
        names = page.locator("#dashboard-items .group-name")
        expect(names).to_have_text(["New Container Group", "New Dynamic Group"])
        first = _groups(page).first
        _drag(page, first.locator(".drag-handle").first, first)
        assert sent == []

        with page.expect_response(re.compile("/reorder")) as saved:
            _drag(
                page,
                first.locator(".drag-handle").first,
                _groups(page).last,
                below=20,
            )
        assert saved.value.ok
        _rest(page)
        page.reload()
        expect(names).to_have_text(["New Dynamic Group", "New Container Group"])


# --- A recording's viewer ---------------------------------------------------------------------------
def test_the_command_that_opens_a_recording_is_copied(
    own_agent: OwnAgent, own_check: tuple[Page, str]
) -> None:
    """A recording of a run not reported, so no alert hears of one."""
    page, name = own_check
    row = own_checks(page, own_agent).filter(
        has=page.get_by_role("heading", name=name, exact=True)
    )
    kept = own_agent.post(
        "/artifacts",
        {
            "agent_id": own_agent.id,
            "check_id": row.get_attribute("data-check-id"),
            "check_result_id": str(uuid4()),
            "check_result_timestamp": datetime.now(UTC).isoformat(),
            "artifact_type": "trace",
            "content_type": "application/zip",
            "filename": "a run.zip",
            "data_base64": base64.b64encode(b"PK\x05\x06" + bytes(18)).decode(),
        },
    )
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.goto(f"/artifacts/{kept['id']}/viewer")
    page.get_by_role("button", name="Copy CLI Command").click()
    expect(page.locator("#copied-message")).to_be_visible()
    copied = page.evaluate("navigator.clipboard.readText()")
    assert copied == "playwright show-trace 'a run.zip'"


# --- Settings, changed and put back -----------------------------------------------------------------
def _setting(page: Page, key: str) -> Locator:
    page.goto("/settings/defaults")
    return page.locator(f"#setting-{key.replace('.', '-')}")


def test_a_switch_and_a_list_among_the_settings_save_as_they_change(
    page_as: Callable[[str], Page],
) -> None:
    """What a new alert, and a new check, start with: nothing that runs reads them."""
    page = page_as("admin")
    switch = "alert.default_notify_on_recovery"
    was_on = _setting(page, switch).get_by_role("checkbox").is_checked()
    for on in (not was_on, was_on):
        card = _setting(page, switch)
        with page.expect_response(lambda got: got.request.method == "POST") as saved:
            card.locator("label").click()
        assert saved.value.ok
        expect(card.get_by_role("checkbox")).to_be_checked(checked=on)
        expect(_setting(page, switch).get_by_role("checkbox")).to_be_checked(checked=on)

    chosen = "check.default_http_method"
    was = _setting(page, chosen).get_by_role("combobox").input_value()
    for value in ("HEAD" if was != "HEAD" else "GET", was):
        card = _setting(page, chosen)
        with page.expect_response(lambda got: got.request.method == "POST") as saved:
            card.get_by_role("combobox").select_option(value)
        assert saved.value.ok
        expect(_setting(page, chosen).get_by_role("combobox")).to_have_value(value)


def test_a_metrics_token_is_copied_and_downloaded(
    page_as: Callable[[str], Page], tmp_path: Path
) -> None:
    """The server is never asked for one, since a new token ends the stored one: the
    answer is given here, with the buttons as partials/settings/metrics_token.html
    draws them."""
    token = "not-a-real-token"
    page = page_as("admin")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.goto("/settings/registration-keys")
    make = page.get_by_role("button", name="Generate Bearer Token")
    asked = make.get_attribute("hx-post")
    assert asked
    page.route(
        f"**{asked}",
        lambda route: route.fulfill(
            content_type="text/html",
            body=f"""<button type="button" id="copy-token-btn" title="Copy to clipboard"
                data-copy-token="{token}">Copy</button>
                <button type="button" title="Download as file"
                data-download-token="{token}">Download</button>
                <p id="copy-confirmation" class="opacity-0">Copied to clipboard!</p>""",
        ),
    )
    make.click()
    page.get_by_title("Copy to clipboard").click()
    expect(page.locator("#copy-confirmation")).to_have_class(re.compile("opacity-100"))
    assert page.evaluate("navigator.clipboard.readText()") == token
    with page.expect_download() as started:
        page.get_by_title("Download as file").click()
    kept = tmp_path / "token"
    started.value.save_as(kept)
    assert started.value.suggested_filename == "luxswirl-metrics-token.txt"
    assert kept.read_text(encoding="utf-8") == token


# --- An outage, and who is on it --------------------------------------------------------------------
JOB = "browser_smoke_job"
# The list is read anew after each of its buttons, from every result of its hours.
SLOW_LIST_MS = 30_000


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
        panel.get_by_label("Name", exact=True).fill(JOB)
        panel.get_by_role("button", name="Create Heartbeat").click()
        failed = panel.get_by_text(re.compile(r"/fail$"))
        expect(failed).to_be_visible()
        address = failed.inner_text().rpartition(" ")[2]
        assert address.startswith(os.environ["SMOKE_URL"].rstrip("/") + "/")

        page.goto("/maintenance-windows")
        page.get_by_role("button", name="New Window").click()
        panel.get_by_label("Name", exact=True).fill(MADE)
        panel.get_by_label("Time zone").fill("UTC")
        ends = datetime.now(UTC) + timedelta(hours=1)
        panel.get_by_label("Ends", exact=True).fill(ends.strftime("%Y-%m-%dT%H:%M"))
        panel.get_by_role("checkbox", name=JOB).check()
        with reloads(page):
            panel.get_by_role("button", name="Create Window").click()
        expect(_window_row(page).get_by_role("button", name="End now")).to_be_visible()

        said = page.request.post(address)
        assert said.ok, f"the job's call was answered {said.status}"
        yield page
    finally:
        _remove_outage(page)


def _outage_row(page: Page) -> Locator:
    """The suite's own outage on the page of outages, whose list is kept a while: one of
    a heartbeat an earlier journey deleted may be on it still, by the same name."""
    page.goto(f"/dashboard?search={JOB}")
    named = page.get_by_role("heading", name=JOB, exact=True)
    check = page.locator("[data-check-id]").filter(has=named)
    own = check.first.get_attribute("data-check-id")
    page.goto("/outages")
    return page.get_by_role("row").filter(has=page.locator(f"[hx-get*='{own}']"))


def test_an_outage_is_listed_and_somebody_says_they_are_on_it(own_outage: Page) -> None:
    page = own_outage
    row = _outage_row(page)
    shown_after_reloads(page, row)
    expect(row).to_contain_text("Down now")
    row.get_by_role("button", name=f"I'm on it: {JOB}").click()
    expect(row).to_contain_text(re.compile(r"since .*\d"), timeout=SLOW_LIST_MS)
    _rest(page)
    page.reload()
    row.get_by_role("button", name=f"Say that nobody is on {JOB}").click()
    expect(row.get_by_role("button", name=f"I'm on it: {JOB}")).to_be_visible(
        timeout=SLOW_LIST_MS
    )
    _rest(page)
    page.get_by_label("Show", exact=True).select_option("72")
    expect(page).to_have_url(re.compile(r"[?&]hours=72"), timeout=SLOW_LIST_MS)
    expect(row).to_be_visible()


def test_a_check_opened_from_an_outage_slides_over_and_closes(own_outage: Page) -> None:
    page = own_outage
    row = _outage_row(page)
    shown_after_reloads(page, row)
    row.get_by_role("button", name=JOB, exact=True).click()
    panel = page.get_by_role("dialog")
    expect(panel.get_by_role("heading", name=JOB, exact=True)).to_be_visible()
    panel.get_by_label("Range:").select_option("24")
    expect(panel.get_by_label("Range:")).to_have_value("24")
    expect(panel.get_by_role("heading", name=JOB, exact=True)).to_be_visible()
    panel.get_by_role("button", name="Close panel").click()
    expect(panel).to_have_count(0)


# --- What a token did -------------------------------------------------------------------------------
def _my_tokens(page: Page) -> Locator:
    page.goto("/dashboard")
    page.get_by_role("button", name="My Account").click()
    tokens = page.locator("#api-tokens")
    expect(tokens).to_be_visible()
    return tokens


def _revoke_tokens(page: Page) -> None:
    tokens = _my_tokens(page)
    mine = tokens.get_by_role("listitem").filter(has=page.get_by_text(MADE, exact=True))
    while left := mine.count():
        confirm(mine.first.get_by_role("button", name="Revoke"))
        expect(mine).to_have_count(left - 1)


@pytest.fixture
def own_token(page_as: Callable[[str], Page]) -> Iterator[tuple[Page, str]]:
    """The admin's browser, and a read-only API token they made."""
    page = page_as("admin")
    _revoke_tokens(page)
    try:
        tokens = _my_tokens(page)
        tokens.locator("#api_token_name").fill(MADE)
        tokens.get_by_role("button", name="Create API Token").click()
        shown = tokens.locator("#api-token-value")
        expect(shown).to_be_visible()
        yield page, shown.inner_text().strip()
    finally:
        _revoke_tokens(page)


def test_what_a_token_asked_is_read_under_api_activity(
    own_token: tuple[Page, str],
) -> None:
    page, token = own_token
    bearer = {"Authorization": f"Bearer {token}"}
    assert page.request.get("/api/v1/admin/me", headers=bearer).ok
    called = page.request.post(
        "/mcp",
        headers={**bearer, "Accept": "application/json, text/event-stream"},
        data={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "whoami", "arguments": {}},
        },
    )
    assert called.ok, f"the tool was answered {called.status}"

    page.goto("/settings/api-activity")
    surfaces = page.get_by_role("navigation", name="Activity surfaces")
    for surface, wanted in (("Admin API", "/api/v1/admin/me"), ("MCP", "whoami")):
        surfaces.get_by_role("link", name=surface).click()
        row = page.locator("[data-call-id]").filter(has_text=wanted)
        expect(row.first).to_contain_text(MADE)
        _rest(page)
        page.get_by_label("Outcome", exact=True).select_option(index=1)
        expect(page).to_have_url(re.compile(r"[?&]outcome=\w+"))
    page.goto("/settings/api-activity?surface=mcp")
    row = page.locator("[data-call-id]").filter(has_text="whoami").first
    row.get_by_role("button", name="Arguments and error").click()
    panel = page.get_by_role("dialog")
    expect(panel.get_by_role("heading", name="whoami")).to_be_visible()
    expect(panel.get_by_text(MADE, exact=True)).to_be_visible()


# --- An account that is locked out, last: it spends most of the sign-ins a server takes -------------
LOCKED = "browser_smoke_locked"
WRONG_PASSWORDS = 5


def _account(page: Page) -> Locator:
    page.goto("/settings/users")
    return page.get_by_role("row").filter(has=page.get_by_text(LOCKED, exact=True))


def _remove_account(page: Page) -> None:
    row = _account(page)
    if row.count():
        confirm(row.get_by_role("button", name="Delete User"))
        expect(row).to_have_count(0)


@pytest.fixture
def locked_out(
    page_as: Callable[[str], Page], browser: Browser
) -> Iterator[tuple[Page, Locator]]:
    """The admin's browser, and the row of a user who gave wrong passwords until the
    server stopped listening."""
    admin = page_as("admin")
    _remove_account(admin)
    try:
        admin.get_by_role("button", name="Create User").click()
        panel = admin.get_by_role("dialog")
        panel.get_by_label("Username").fill(LOCKED)
        panel.get_by_label("Password", exact=False).first.fill(
            f"{secrets.token_urlsafe(18)}aA1!"
        )
        panel.get_by_label("Role").select_option("viewer")
        with reloads(admin):
            panel.get_by_role("button", name="Create User").click()
        expect(_account(admin)).to_have_count(1)

        context = browser.new_context(base_url=os.environ["SMOKE_URL"].rstrip("/"))
        try:
            guess = context.new_page()
            for _ in range(WRONG_PASSWORDS):
                guess.goto("/login")
                guess.get_by_label("Username").fill(LOCKED)
                guess.get_by_label("Password").fill("wrong")
                guess.get_by_role("button", name="Sign In").click()
                guess.wait_for_load_state("networkidle")
        finally:
            context.close()
        row = _account(admin)
        expect(row).to_contain_text("Locked")
        yield admin, row
    finally:
        _remove_account(admin)


def test_an_admin_unlocks_an_account(locked_out: tuple[Page, Locator]) -> None:
    page, row = locked_out
    with reloads(page):
        row.get_by_title("Unlock Account").click()
    expect(row).to_contain_text("Active")
    expect(row).not_to_contain_text("Locked")
    expect(row.get_by_title("Unlock Account")).to_have_count(0)
