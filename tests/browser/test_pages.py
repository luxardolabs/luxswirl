# luxarch:browser-smoke-pages asset v1 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit browser-smoke-pages`.
"""One browser-smoke test per page of the deployed stack (tests/browser/test_pages.py).

Emitted by `luxarch --emit browser-smoke-pages`; the guard's file, unedited. The pages come from
`make smoke-browser` (the app image's route table, or SMOKE_BROWSER_PAGES), the judging from the
browser-smoke conftest beside it: signed out, then as each role in journeys.ROLES. Your own tests go
in journeys.py.
"""

from __future__ import annotations

from collections.abc import Callable


def test_page(smoke_page: str, judge_page: Callable[[str], None]) -> None:
    judge_page(smoke_page)
