"""The colors and the shapes that say how a check, an agent or a job is.

Each state has one token, one shape and one word. Its color reads on every surface it is
drawn on (WCAG 2.2 AA: 4.5:1 for text, 3:1 for a bar), and nobody needs it: two states
that share a color share a shape too, and say different words.
"""

from __future__ import annotations

import re
import tomllib
from typing import Any

import pytest
from _paths import BACKEND_ROOT, REPO_ROOT
from app.web.templates import templates
from jinja2 import UndefinedError

pytestmark = pytest.mark.unit

STATES = {
    "up": "Up",
    "degraded": "Degraded",
    "late": "Late",
    "down": "Down",
    "unknown": "Unknown",
    "paused": "Paused",
    "maintenance": "In maintenance",
}
TOKENS = [state for state in STATES if state != "late"]
SURFACES = ("canvas", "surface", "surface-2")
CSS = (BACKEND_ROOT / "static/css/input.css").read_text()

type Color = tuple[float, ...]


def _token(name: str) -> Color:
    found = re.findall(rf"--color-{name}: (\d+) (\d+) (\d+);", CSS)
    assert len(found) == 1, name
    return tuple(int(part) / 255 for part in found[0])


def _luminance(color: Color) -> float:
    linear = [
        v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4 for v in color
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(one: Color, other: Color) -> float:
    dark, light = sorted((_luminance(one), _luminance(other)))
    return (light + 0.05) / (dark + 0.05)


def _tint(color: Color, under: Color, share: float) -> Color:
    return tuple(c * share + u * (1 - share) for c, u in zip(color, under, strict=True))


def _states(call: str, **context: Any) -> str:
    return templates.env.from_string(
        "{% from 'macros/states.html' import state_badge, state_bars, state_frame, "
        "state_mark, state_note %}" + call
    ).render(**context)


def test_the_declared_colors_are_the_stylesheets() -> None:
    config = tomllib.loads((REPO_ROOT.parent.parent / ".luxarch.toml").read_text())
    (declared,) = (t["color_tokens"] for t in config["target"] if "color_tokens" in t)
    drawn = {
        name: "#" + "".join(f"{int(part):02x}" for part in channels.split())
        for name, channels in re.findall(r"--color-([\w-]+): (\d+ \d+ \d+);", CSS)
    }
    assert declared == drawn


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize(
    "text",
    ["fg", "fg-muted", "fg-subtle", "accent-text", "success", "warning", "danger-text"]
    + [f"state-{state}-text" for state in TOKENS],
)
def test_text_reads_on_every_surface(text: str, surface: str) -> None:
    assert _contrast(_token(text), _token(surface)) >= 4.5


@pytest.mark.parametrize("under", ["surface", "surface-2"])
@pytest.mark.parametrize("state", TOKENS)
def test_a_badge_reads_on_its_own_tint(state: str, under: str) -> None:
    badge = _states("{{ state_badge(state) }}", state=state)
    share = re.search(rf"bg-state-{state}/(\d+) ", badge)
    assert share, badge
    fill = _tint(_token(f"state-{state}"), _token(under), int(share[1]) / 100)
    assert _contrast(_token(f"state-{state}-text"), fill) >= 4.5


@pytest.mark.parametrize("state", TOKENS)
def test_a_bar_shows_on_its_strip(state: str) -> None:
    for surface in ("canvas", "surface"):
        assert _contrast(_token(f"state-{state}"), _token(surface)) >= 3


@pytest.mark.parametrize(
    ("fill", "text"), [("accent", "accent-fg"), ("danger", "danger-fg")]
)
def test_a_button_reads(fill: str, text: str) -> None:
    assert _contrast(_token(text), _token(fill)) >= 4.5


@pytest.mark.parametrize("surface", SURFACES)
def test_the_focus_outline_shows(surface: str) -> None:
    assert _contrast(_token("focus"), _token(surface)) >= 3


@pytest.mark.parametrize("state", TOKENS)
def test_a_state_is_a_class_of_the_stylesheet(state: str) -> None:
    config = (REPO_ROOT / "tailwind.config.js").read_text()
    assert f"var(--color-state-{state})" in config
    assert f"var(--color-state-{state}-text)" in config


def test_each_state_has_a_word_and_a_shape_of_its_own() -> None:
    drawn: dict[str, tuple[str, str]] = {}
    for state, word in STATES.items():
        badge = _states("{{ state_badge(state) }}", state=state)
        shape = re.search(r"<svg.*?</svg>", badge, re.DOTALL)
        assert shape, badge
        assert re.search(rf">{word}</span>$", badge), badge
        drawn[state] = (shape[0], word)
    # A late call and a slow check are one state by their color and shape, told by the word.
    assert drawn["late"][0] == drawn["degraded"][0]
    assert len({shape for shape, _ in drawn.values()}) == len(TOKENS)


@pytest.mark.parametrize(
    "call",
    [
        "{{ state_badge('sideways') }}",
        "{{ state_mark('sideways') }}",
        "{{ state_frame('sideways') }}",
        "{% call state_note('sideways') %}x{% endcall %}",
    ],
)
def test_a_state_nobody_declared_fails_the_render(call: str) -> None:
    with pytest.raises(UndefinedError):
        _states(call)


def test_a_mark_is_named_for_a_screen_reader() -> None:
    assert 'aria-label="Status: Down"' in _states("{{ state_mark('down') }}")
    named = _states("{{ state_mark('down', title=name) }}", name='a "b"')
    assert 'aria-label="Status: a &#34;b&#34;"' in named


def _bar(
    success: bool | None, *, degraded: bool = False, ago: int = 0
) -> dict[str, Any]:
    return {
        "success": success,
        "degraded": degraded,
        "minutes_ago": ago,
        "count": 0 if success is None else 1,
        "avg_latency": 12.5,
    }


def test_a_bars_height_says_its_state() -> None:
    strip = _states(
        "{{ state_bars(bars) }}",
        bars=[_bar(None), _bar(True), _bar(True, degraded=True), _bar(False)],
    )
    drawn = re.findall(
        r'data-bar="(\w+)" title="([^"]*)"><span class="[^"]*\b(h-\S+) from-state-(\w+)',
        strip,
    )
    assert drawn == [
        ("unknown", "0m ago - No data", "h-1/5", "unknown"),
        ("up", "0m ago - ✓ Up (1 check, 12.5ms avg)", "h-1/2", "up"),
        ("degraded", "0m ago - ⚠ Degraded (1 check, 12.5ms avg)", "h-3/4", "degraded"),
        ("down", "0m ago - ✗ Down (1 check, 12.5ms avg)", "h-full", "down"),
    ]
    assert "Of the last 4 minutes, 1 down, 1 degraded, 1 up</p>" in strip


def test_bars_with_nothing_to_say_are_stubs() -> None:
    strip = _states("{{ state_bars([], blank=7) }}")
    assert strip.count('data-bar="unknown"') == 7
    assert "No results in this time" in strip


def test_a_type_of_check_has_no_states_color() -> None:
    types = ["http", "ping", "tcp", "json", "dns", "mysql", "postgres", "synthetic"]
    drawn = {
        templates.env.from_string(
            "{% from 'macros/badges.html' import check_type_badge %}"
            "{{ check_type_badge(kind) }}"
        )
        .render(kind=kind)
        .replace(kind, "")
        for kind in types
    }
    assert len(drawn) == 1


@pytest.mark.parametrize(
    ("status", "state", "label"),
    [
        ("healthy", "up", "Healthy"),
        ("pending", "degraded", "Pending"),
        ("offline", "down", "Offline"),
        ("disabled", "paused", "Disabled"),
        ("never heard of", "unknown", "Never Heard Of"),
    ],
)
def test_a_systems_dot_is_the_shape_of_its_state(
    status: str, state: str, label: str
) -> None:
    dot = templates.env.from_string(
        "{% from 'macros/badges.html' import status_dot %}{{ status_dot(status) }}"
    ).render(status=status)
    assert f"text-state-{state}-text" in dot
    assert f'aria-label="Status: {label}"' in dot


def test_a_notice_has_a_tone_and_says_its_body() -> None:
    source = (
        "{% from 'macros/cards.html' import notice %}"
        "{% call notice(tone, role='alert') %}{{ said }}{% endcall %}"
    )
    drawn = templates.env.from_string(source).render(tone="danger", said="<b>")
    assert 'role="alert"' in drawn
    assert "text-danger-text" in drawn
    assert "&lt;b&gt;" in drawn
    with pytest.raises(UndefinedError):
        templates.env.from_string(source).render(tone="loud", said="x")
