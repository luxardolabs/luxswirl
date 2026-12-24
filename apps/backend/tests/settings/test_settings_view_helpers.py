"""The settings form's text is parsed to the setting's stored type."""

from __future__ import annotations

import pytest
from app.services.views.settings_view_service import SettingsViewService

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "value_type", "parsed"),
    [
        ("42", "int", 42),
        ("-3", "int", -3),
        ("1.5", "float", 1.5),
        ("on", "bool", True),
        ("false", "bool", False),
        ("x", None, "x"),
    ],
)
def test_parse_value(value: str, value_type: str | None, parsed: object) -> None:
    assert SettingsViewService._parse_value(value, value_type) == parsed


@pytest.mark.parametrize(
    ("value", "value_type"),
    [
        ("1_20", "int"),
        ("\u0661\u0662\u0660", "int"),
        ("1.5", "int"),
        ("", "int"),
        ("1_0.5", "float"),
        ("nan", "float"),
        ("inf", "float"),
        ("enabled", "bool"),
        ("", "bool"),
    ],
)
def test_text_that_is_no_value_of_the_type_is_refused(
    value: str, value_type: str
) -> None:
    with pytest.raises(ValueError):
        SettingsViewService._parse_value(value, value_type)
