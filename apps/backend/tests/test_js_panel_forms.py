"""The app's scripts name the page's own elements.

Every slide-over form is swapped into the panel container, and `onPanelForm`
sets it up there. A script that waits for a swap into an id no template has does
nothing: its form opens with its tags missing, its boxes unwired.
"""

from __future__ import annotations

import re

import pytest
from _paths import BACKEND_ROOT

pytestmark = pytest.mark.unit

_JS = BACKEND_ROOT / "static/js"
_TEMPLATES = BACKEND_ROOT / "templates"
_SWAP_TARGET = re.compile(r"(?:detail\.target|panel)\.id\s*[!=]==\s*'([\w-]+)'")
_PANEL_FORM = re.compile(r"onPanelForm\(\s*'([^']+)'")


def _scripts() -> dict[str, str]:
    return {path.name: path.read_text() for path in sorted(_JS.glob("*.js"))}


def _markup() -> str:
    return "\n".join(p.read_text() for p in sorted(_TEMPLATES.rglob("*.html")))


def test_the_status_page_script_holds_no_element_of_the_page_it_loaded_with() -> None:
    """A filter change swaps the body and the module is not run again: a listener on
    an element is gone with it, and a figure read at load is of the old list."""
    script = _scripts()["status-bulk.js"]
    assert re.findall(r"getElementById\([^)]*\)\??\.addEventListener", script) == []
    assert re.findall(r"^(?:let|var) (\w+)", script, re.MULTILINE) == ["deleteAsked"]


def test_a_bulk_delete_is_armed_only_by_the_answer_to_its_first_click() -> None:
    """A double click asks once and deletes nothing: the timer that stands for an
    armed button is set in the answer's own callback alone."""
    script = _scripts()["status-bulk.js"]
    asked, answered = script.split("function askDelete")[1].split("}).then(() => {")
    assert "setTimeout" not in asked
    assert "asked.timer = setTimeout(disarmDelete" in answered.split("\n}\n")[0]
    assert script.count("setTimeout(disarmDelete") == 1


def test_every_swap_target_a_script_waits_for_is_in_a_template() -> None:
    markup = _markup()
    waited = {
        (name, target)
        for name, script in _scripts().items()
        for target in _SWAP_TARGET.findall(script)
    }

    assert waited, "no swap target found: the scan reads nothing"
    missing = {(n, t) for n, t in waited if f'id="{t}"' not in markup}
    assert missing == set()


def test_every_panel_form_a_script_sets_up_is_in_a_template() -> None:
    markup = _markup()
    selectors = {
        (name, selector)
        for name, script in _scripts().items()
        for selector in _PANEL_FORM.findall(script)
    }

    assert {name for name, _ in selectors} == {
        "agents.js",
        "alerts-form.js",
        "check-assignment-selector.js",
        "check-form.js",
        "heartbeat-form.js",
        "import-export.js",
        "jobs.js",
        "maintenance-form.js",
        "report-form.js",
        "status-pages.js",
    }
    for name, selector in selectors:
        found = re.fullmatch(r"#([\w-]+)|form\[([\w-]+)\]", selector)
        assert found, f"{name}: {selector}"
        wanted = f'id="{found[1]}"' if found[1] else f"{found[2]}="
        assert wanted in markup, f"{name} sets up {selector}, which no template has"


def test_a_panel_form_is_set_up_once_its_swap_has_settled() -> None:
    """Over an open panel, htmx puts each new element's own class and style back as
    the swap settles, undoing what was set on it at `htmx:afterSwap`."""
    scripts = _scripts()

    for name in ("panel-form.js", "check-assignment-selector.js"):
        listened = re.findall(r"addEventListener\('(htmx:\w+)'", scripts[name])
        assert listened == ["htmx:afterSettle"], name


def test_every_field_s_pattern_is_one_a_browser_reads() -> None:
    """A browser compiles `pattern` with the `v` flag, under which a bare `-` ending
    a class is an error, and ignores a pattern it cannot compile."""
    found = re.findall(r"""'pattern': (['"])(.*?)\1""", _markup())
    patterns = [pattern.replace("\\\\", "\\") for _, pattern in found]

    assert patterns
    assert [p for p in patterns if re.search(r"(?<!\\)-\]", p)] == []


def test_every_tags_remove_button_says_which_tag_it_removes() -> None:
    """The button holds an icon alone, so its name is given where it is made, once for
    every page that draws tags."""
    scripts = _scripts()
    assert "setAttribute('aria-label', `Remove ${tag}`)" in scripts["tag-pill.js"]
    named_again = [
        name
        for name, script in scripts.items()
        if name != "tag-pill.js" and "`Remove ${" in script
    ]
    assert named_again == []


def test_a_columns_own_alignment_wins_over_its_tables() -> None:
    """`.table th` is stronger than `text-right`, so it may not align the heading."""
    css = (BACKEND_ROOT / "static/css/input.css").read_text()
    stronger = re.findall(r"^\s*\.table th \{(.*?)\}", css, re.MULTILINE | re.DOTALL)
    assert stronger, "no rule for a table's headings: the scan reads nothing"
    assert not [rule for rule in stronger if "text-left" in rule]
