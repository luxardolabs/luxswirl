"""A page's element that polls stays in the page after each answer.

An answer swapped in as outerHTML takes the place of the element that asked, its
hx-trigger with it, so a page asks once and never again. A partial that draws itself
whole, trigger included, may (the job status, which stops polling once it is done).
"""

from __future__ import annotations

import re
from pathlib import Path

import app
import pytest

pytestmark = pytest.mark.unit

WEB = Path(app.__file__).parent / "templates" / "web"
TAG = re.compile(r"<\w+(?:[^>{]|\{\{.*?\}\}|\{%.*?%\}|\{)*>", re.DOTALL)


def test_no_page_replaces_an_element_that_polls() -> None:
    polling = [
        (page.name, tag)
        for page in sorted((WEB / "pages").glob("**/*.html"))
        for tag in TAG.findall(page.read_text())
        if re.search(r"""hx-trigger=["']every """, tag)
    ]
    assert {name for name, _ in polling} >= {"jobs.html", "status.html"}
    assert [name for name, tag in polling if 'hx-swap="outerHTML"' in tag] == []


def test_a_bulk_action_s_answer_keeps_the_summary_polling() -> None:
    answer = (WEB / "partials/checks/bulk_oob_response.html").read_text()
    assert '<div id="status-summary" hx-swap-oob="innerHTML">' in answer
