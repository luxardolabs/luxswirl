"""What check-form.js and the check form agree on by name.

The script's clicks need a browser; this holds that each element it fills or opens is
in the form, and that it listens for what a browser says of a field it refuses.
"""

from __future__ import annotations

import pytest
from _paths import BACKEND_ROOT

pytestmark = pytest.mark.unit

_SCRIPT = (BACKEND_ROOT / "static/js/check-form.js").read_text()
_FORM = (
    BACKEND_ROOT / "templates/web/partials/panels/checks/check_form_panel.html"
).read_text()


@pytest.mark.parametrize(
    "element", ["tags-posted", "assignment-field", "advanced-settings-content"]
)
def test_each_element_the_script_changes_is_in_the_form(element: str) -> None:
    assert f"getElementById('{element}')" in _SCRIPT
    assert f'id="{element}"' in _FORM


def test_a_refused_field_opens_the_closed_settings() -> None:
    """A browser will not say why it blocks a save when the field is hidden."""
    listener = _SCRIPT.split("addEventListener('invalid'")[1].split("}, true);")[0]

    assert "#advanced-settings-content" in listener
    assert "toggleAdvancedSettings()" in listener


def test_the_tags_are_drawn_unposted_as_the_form_opens() -> None:
    drawn = _SCRIPT.split("function initTags")[1].split("\n}")[0]

    assert "renderTags()" in drawn
    assert "changeTags" not in drawn
