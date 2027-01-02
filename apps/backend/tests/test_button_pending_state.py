"""A button that sends a write shows it is in flight until the server answers.

While the request is pending the button is disabled (a second click sends
nothing) and its icon gives way to a spinner. HTMX does both: it sets
`disabled` on each `hx-disabled-elt` and puts `htmx-request` on the element
the request names as its indicator (the button's own spinner), which the
`btn-busy-only` / `btn-idle-only` rules in input.css show in place of the icon.
"""

from __future__ import annotations

import re

import pytest
from _paths import BACKEND_ROOT
from app.web.templates import templates

pytestmark = pytest.mark.unit

ICON = '<span class="i">*</span>'


def _render(call: str) -> str:
    # The icon is built with {% set %}, as callers build theirs.
    source = (
        '{% from "macros/buttons.html" import icon_btn, text_btn, '
        "confirm_action_btn %}{% set icon %}" + ICON + "{% endset %}" + call
    )
    html = templates.env.from_string(source).render()
    return re.sub(r"\s+", " ", html)


@pytest.mark.parametrize(
    "call",
    [
        "{{ icon_btn(icon, hx_post='/x') }}",
        "{{ icon_btn(icon, hx_delete='/x') }}",
        "{{ text_btn(icon, 'Go', hx_post='/x') }}",
        "{{ text_btn(icon, 'Go', hx_delete='/x') }}",
        "{{ confirm_action_btn(icon_svg=icon, hx_delete='/x', hx_target='#row') }}",
    ],
)
def test_a_button_that_writes_disables_itself_and_carries_a_spinner(call: str) -> None:
    html = _render(call)

    assert 'hx-disabled-elt="this" hx-indicator="find .btn-busy-only"' in html
    assert 'class="btn-busy-only' in html
    assert re.search(r'class="btn-idle-only[^"]*">\s*' + re.escape(ICON), html)


def test_the_confirm_button_sends_its_request_from_itself() -> None:
    """htmx.ajax puts the in-flight state on its source, which is the button."""
    html = _render("{{ confirm_action_btn(icon_svg=icon, hx_post='/x') }}")
    script = (BACKEND_ROOT / "static/js/app.js").read_text()

    assert "sendConfirmedAction($el)" in html
    assert "data-ajax-source" not in html
    assert "source: ajaxSource ? document.querySelector(ajaxSource) : button" in script


def test_a_submit_button_carries_the_spinner_its_form_shows() -> None:
    """The form sends the request, so the form's in-flight rule shows the spinner
    and holds the button; HTMX disabling it would drop it from the submission."""
    html = _render("{{ text_btn(icon, 'Save') }}")

    assert 'type="submit"' in html
    assert "hx-disabled-elt" not in html
    assert 'class="btn-busy-only' in html


@pytest.mark.parametrize(
    "call",
    [
        "{{ icon_btn(icon, hx_get='/panel') }}",
        "{{ text_btn(icon, 'Open', href='/page') }}",
        "{{ text_btn(icon, 'Copy', type='button') }}",
    ],
)
def test_a_button_that_only_reads_is_left_as_it_was(call: str) -> None:
    html = _render(call)

    assert "hx-disabled-elt" not in html
    assert "btn-busy-only" not in html


def test_a_callers_own_indicator_comes_first_and_wins() -> None:
    """The browser keeps an attribute's first value, so a caller's hx-indicator
    (extra_attrs) is written before the macro's default."""
    html = _render(
        "{{ text_btn(icon, 'Ping', type='button', hx_post='/x', "
        "extra_attrs='hx-indicator=\"#ping-spinner\"') }}"
    )

    assert html.index('hx-indicator="#ping-spinner"') < html.index(
        'hx-indicator="find .btn-busy-only"'
    )


@pytest.mark.parametrize(
    "call",
    [
        "{{ icon_action('trash', 'Go', hx_post='/x') }}",
        "{{ icon_action('trash', 'Go', hx_delete='/x') }}",
        "{{ confirm_action('Send now', hx_post='/x') }}",
        "{{ confirm_delete('/x', target_id='row') }}",
    ],
)
def test_an_action_drawn_by_the_library_is_held_with_its_spinner(call: str) -> None:
    html = _library(call)
    assert html.count("hx-disabled-elt=") == 1
    assert 'hx-disabled-elt="this"' in html
    assert 'hx-indicator="find .btn-busy-only"' in html
    assert 'class="btn-busy-only' in html


def test_a_two_click_action_describes_its_request() -> None:
    """sendConfirmedAction reads these from the button at the second click."""
    html = _library("{{ confirm_delete('/x', target_id='row') }}")
    for part in (
        'data-ajax-method="DELETE"',
        'data-ajax-url="/x"',
        'data-ajax-target="#row"',
        'data-ajax-swap="outerHTML"',
        "sendConfirmedAction($el)",
        'title="Delete"',
        '<span class="sr-only">Delete</span>',
    ):
        assert part in html, part
    assert "hx-delete" not in html


def test_an_action_that_only_reads_has_no_spinner() -> None:
    html = _library("{{ icon_action('eye', 'View', hx_get='/x') }}")
    assert "hx-indicator" not in html
    assert "btn-busy-only" not in html


def _library(call: str) -> str:
    source = (
        '{% from "macros/actions.html" import confirm_action, confirm_delete, '
        "icon_action %}" + call
    )
    html = templates.env.from_string(source).render()
    # xmlattr writes $el and the arrow of a script as text, escaped.
    return re.sub(r"\s+", " ", html).replace("&#39;", "'").replace("&gt;", ">")


def test_a_two_click_action_carries_what_else_its_request_needs() -> None:
    html = _library(
        "{{ confirm_action('Go', hx_post='/x', after='reload', "
        "ajax_source='#list', page_version_from='#version') }}"
    )
    for part in (
        'data-ajax-after="reload"',
        'data-ajax-source="#list"',
        'data-page-version-from="#version"',
        'data-confirm-timeout="3000"',
    ):
        assert part in html, part
    plain = _library("{{ confirm_action('Go', hx_post='/x') }}")
    for name in ("data-ajax-after", "data-ajax-source", "data-page-version-from"):
        assert name not in plain


def test_what_an_armed_action_does_is_said_while_it_is_armed() -> None:
    """The note and the button share one armed state, which lasts long enough to read."""
    html = _library(
        "{{ confirm_action(icon='trash', hx_delete='/x', armed_note='It moves <b>.') }}"
    )
    assert html.count('x-data="{ confirm: false }"') == 1
    assert html.index("x-data=") < html.index("<button") < html.index("</button>")
    note = html[html.index("</button>") :]
    assert 'x-show="confirm"' in note
    assert 'role="status"' in note
    assert "It moves &lt;b>." in note
    assert 'data-confirm-timeout="10000"' in html
    assert 'role="status"' not in _library("{{ confirm_delete('/x', 'row') }}")


def test_a_small_action_takes_any_other_attribute() -> None:
    html = _library(
        "{{ icon_action('trash', 'Go', hx_post='/x', id='one', disabled=true, "
        "attrs={'data-what': 'a\"b', 'hx-sync': '#x:replace'}) }}"
    )
    for part in (
        'id="one"',
        " disabled",
        'data-what="a&#34;b"',
        'hx-sync="#x:replace"',
        'hx-indicator="find .btn-busy-only"',
    ):
        assert part in html, part
