"""An agent card's chart: each point says its own value, and one with none is not
drawn."""

from __future__ import annotations

import re

import pytest
from app.web.templates import templates

pytestmark = pytest.mark.unit

_NUMBER = r"-?\d+(?:\.\d+)?"
_PAIR = rf"{_NUMBER},{_NUMBER}"
_PATH = re.compile(rf"M {_PAIR}(?: C {_PAIR} {_PAIR} {_PAIR}| L {_PAIR})*(?: Z)?")


def _drawn(values: list[float | None] | None) -> str:
    source = "{% from 'macros/agents.html' import sparkline %}{{ sparkline(values) }}"
    return templates.env.from_string(source).render(values=values)


def _points(chart: str) -> list[tuple[float, float, str]]:
    zones = re.findall(
        r'<circle\s+cx="([^"]*)"\s+cy="([^"]*)"\s+r="8".*?<title>(.*?)</title>',
        chart,
        re.DOTALL,
    )
    return [(float(x), float(y), said) for x, y, said in zones]


@pytest.mark.parametrize(
    ("values", "points"),
    [
        ([5, 10], [(0, 35, "5.0"), (300, 10, "10.0")]),
        ([None, 3, 7], [(150, 38.571, "3.0"), (300, 10, "7.0")]),
        ([4, None, 8.25], [(0, 35.758, "4.0"), (300, 10, "8.2")]),
        ([0, 0, None], [(0, 60, "0.0"), (150, 60, "0.0")]),
        ([None, 3], [(300, 10, "3.0")]),
        ([3], [(150, 10, "3.0")]),
    ],
)
def test_each_point_says_its_own_value(
    values: list[float | None], points: list[tuple[float, float, str]]
) -> None:
    chart = _drawn(values)
    drawn = _points(chart)

    assert [said for *_, said in drawn] == [f"Value: {value}" for *_, value in points]
    for (x, y, _), (wanted_x, wanted_y, _) in zip(drawn, points, strict=True):
        assert (x, y) == pytest.approx((wanted_x, wanted_y), abs=0.01)

    # The dot shown on a hover says the same.
    assert re.findall(r"<title>(.*?)</title>", chart) == [
        said for *_, said in drawn for _ in range(2)
    ]
    area, line = re.findall(r'<path\s+d="([^"]*)"', chart)
    assert _PATH.fullmatch(area), area
    assert _PATH.fullmatch(line), line
    # The filled area ends under the last point and starts under the first.
    ends = [float(x) for x in re.findall(rf"L ({_NUMBER}),60(?= L| Z)", area)[-2:]]
    assert ends == [drawn[-1][0], drawn[0][0]]


@pytest.mark.parametrize("values", [None, [], [None], [None, None]])
def test_no_value_is_no_data(values: list[float | None] | None) -> None:
    chart = _drawn(values)

    assert "No data available" in chart
    assert "<svg" not in chart
