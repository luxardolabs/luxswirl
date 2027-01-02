"""Every label and value of a page's description lists is where a screen reader looks for
it: in the `<dl>` itself, or in a `<div>` that is."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any

import pytest
from app.core.rate_limit import limiter

pytestmark = [pytest.mark.route_smoke, pytest.mark.integration]

VOID = frozenset(
    [
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "source",
        "track",
        "wbr",
    ]
)
PAGE = re.compile(r'(?:href|hx-get|data-url)="(/[^"/][^"]*)"')


class _Lists(HTMLParser):
    """Each `<dt>` and `<dd>` by the elements it stands in, the nearest last."""

    def __init__(self) -> None:
        super().__init__()
        self.within: list[str] = []
        self.terms = 0
        self.astray: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("dt", "dd"):
            self.terms += 1
            if self.within[-1:] != ["dl"] and self.within[-2:] != ["dl", "div"]:
                self.astray.append(f"<{tag}> in {' > '.join(self.within[-3:])}")
        if tag not in VOID:
            self.within.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.within:
            while self.within.pop() != tag:
                pass


def _read(markup: str) -> _Lists:
    lists = _Lists()
    lists.feed(markup)
    return lists


def test_a_label_too_deep_in_its_list_is_found() -> None:
    assert not _read("<dl><div><dt>a</dt><dd>b</dd></div><dt>c</dt></dl>").astray
    assert _read("<dl><div><div><dt>a</dt></div></div></dl>").astray
    assert _read("<div><dd>b</dd></div>").astray


async def test_each_label_and_value_stands_in_its_list(
    smoke_world: dict[str, Any],
) -> None:
    astray: set[str] = set()
    terms = 0
    seen: set[str] = set()
    waiting = [
        "/dashboard",
        "/settings",
        "/jobs/create-form?job_type=network_scan",
        "/jobs/create-form?job_type=network_discover",
    ]
    while waiting:
        url = waiting.pop().replace("&amp;", "&")
        if url in seen or url.startswith(("/static/", "/logout")):
            continue
        seen.add(url)
        limiter.reset()
        page = await smoke_world["client"].get(url, headers=smoke_world["web_headers"])
        if "text/html" not in page.headers.get("content-type", ""):
            continue
        lists = _read(page.text)
        terms += lists.terms
        astray |= {f"{url}: {where}" for where in lists.astray}
        waiting += PAGE.findall(page.text)
    assert {"/settings", "/settings/users", "/agents"} <= seen
    assert terms > 50
    assert not astray, "\n".join(sorted(astray))
