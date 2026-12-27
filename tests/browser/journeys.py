# luxarch:browser-smoke-journeys asset v2 - emitted once by `luxarch --emit browser-smoke-journeys`; this file is yours, and re-emitting never replaces it.
"""LuxSwirl's browser-smoke settings, sign-in and journeys (tests/browser/journeys.py).

`make smoke-browser` runs it with the guard's conftest.py and test_pages.py beside it, against the
deployed dev stack. A journey proves the browser half (a panel opens, a form posts, a script runs);
permissions and data are the pytest suite's. Each leaves the stack as it found it, a failed one too:
the one thing any of them writes is its own private status page. --playbook browser-smoke.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Locator, Page

# Dev-stack users of these roles alone (SMOKE_BROWSER_ENV_FILE holds their passwords).
ROLES: tuple[str, ...] = ("viewer", "editor", "admin")

# The suite holds every role to every page, and some of ours are for one or two roles. Those are left
# out there and judged here, as each role that may open them, by the same judge
# (test_a_page_for_some_roles).
EDITORS = ("editor", "admin")
ADMINS = ("admin",)
PAGES_FOR: dict[str, tuple[str, ...]] = {
    "/alerting/outside-watch": ADMINS,
    "/alerting/platform-alerts/new": EDITORS,
    "/alerting/starter-alerts": EDITORS,
    "/checks/assignment-mode-selector": EDITORS,
    "/checks/create-form": EDITORS,
    "/heartbeats/new": EDITORS,
    "/maintenance-windows/new": EDITORS,
    "/notification-providers/create-form": EDITORS,
    "/database-health": ADMINS,
    "/database-health/chart-data": ADMINS,
    "/database-health/refresh": ADMINS,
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
    **{
        path: f"for {' and '.join(roles)} alone: test_a_page_for_some_roles judges it"
        for path, roles in PAGES_FOR.items()
    },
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
    "/checks/create-form": "the new-check panel",
    "/checks/detail/empty": "the dashboard's empty check panel",
    "/database-health/chart-data": "the growth chart's figures",
    "/database-health/refresh": "the Database Health page's figures",
    "/heartbeats/new": "the new-heartbeat panel",
    "/internal/summary": "the dashboard's figures",
    "/jobs/create-form": "the new-job panel",
    "/jobs/partials/table": "the jobs table",
    "/maintenance-windows/new": "the new-window panel",
    "/notification-providers/create-form": "the new-provider panel",
    "/profile": "the My Account panel",
    "/profile/activity": "the My Account panel's activity",
    "/registration-keys/create-form": "the new-key panel",
    "/settings/scripts/new": "the new-script panel",
    "/settings/secrets/new": "the new-secret panel",
    "/settings/users/create-form": "the new-user panel",
    "/settings/users/partials/table": "the users table",
    "/status-pages/create-form": "the new-status-page panel",
}

AXE_FAIL_IMPACTS: set[str] = {"serious", "critical"}


def sign_in(page: Page, user: str, password: str) -> None:
    page.goto("/login")
    page.get_by_label("Username").fill(user)
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Sign In").click()
    expect(page.get_by_role("button", name="Logout")).to_be_visible()


@pytest.mark.parametrize("path", PAGES_FOR)
def test_a_page_for_some_roles(
    path: str, judge_page: Callable[[str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """As test_page, for the roles that may open it."""
    monkeypatch.setattr("journeys.ROLES", PAGES_FOR[path])
    judge_page(path)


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
            anchor = _row(reader).get_by_role("link", name=link, exact=True)
            # Opened in the same tab: the suite's watcher cannot read a new tab's first
            # answer (its on_response asks for the frame before the tab has one).
            anchor.evaluate("a => a.removeAttribute('target')")
            anchor.click()
            expect(reader).to_have_url(re.compile(PRIVATE_PATH + "$"))
            expect(reader.get_by_role("heading", name=PRIVATE_NAME)).to_be_visible()
            reader.wait_for_load_state()  # left half loaded, its files count as failed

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
def test_a_check_opens_its_panel(role: str, page_as: Callable[[str], Page]) -> None:
    page = page_as(role)
    row, name = _first_check(page)
    row.click()
    panel = page.locator("#check-detail-panel")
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


def test_a_panel_closes_by_escape_and_by_cancel(page_as: Callable[[str], Page]) -> None:
    page = page_as("editor")
    page.goto("/status-pages")
    panel = page.get_by_role("dialog")
    for close in (
        lambda: page.keyboard.press("Escape"),
        lambda: panel.get_by_role("button", name="Cancel").click(),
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
