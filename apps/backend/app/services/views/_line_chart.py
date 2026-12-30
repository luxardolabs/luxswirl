"""The line a check's panel draws of its response times, or of its job's run times:
every coordinate worked out here, for `macros/charts.html` to draw."""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, NamedTuple


class ChartPoint(NamedTuple):
    """One value on the line; None leaves its place empty."""

    value: float | None
    success: bool | None
    at: datetime | str


def line_chart(
    points_in: Sequence[ChartPoint],
    shown: Callable[[float], str],
    *,
    spelled: bool = False,
    time_format: str = "%I:%M%p",
) -> dict[str, Any]:
    """The chart of `points_in`, oldest first, its values written by `shown`. `spelled`
    has each point carry that text too, in place of its milliseconds."""
    chart_data: dict[str, Any] = {
        "width": 800,
        "height": 200,
        "points": [],
        "path_length": 0.0,
        "curve_path": "",
        "labels": {
            "y_axis": {
                "max": {"value": 0, "text": shown(0), "y": 15},
                "middle": {"value": 0, "text": shown(0), "y": 105},
                "min": {"value": 0, "text": shown(0), "y": 195},
            },
            "x_axis": {
                "start": {"time": "", "text": "", "x": 10},
                "middle": {"time": "", "text": "", "x": 400},
                "end": {"time": "", "text": "", "x": 790},
            },
        },
        "has_data": False,
        # How the times under it are written.
        "time_format": time_format,
    }

    if points_in:
        values = [h.value for h in points_in if h.value is not None]

        if values:
            chart_data["has_data"] = True

            # Calculate data bounds
            highest = max(values)
            lowest = min(values)
            spread = highest - lowest if highest > lowest else highest
            spread = spread if spread > 0 else 1

            # Build chart points with coordinates
            points: list[dict[str, Any]] = []
            num_points = len(points_in)
            for i, h in enumerate(points_in):
                if h.value is not None:
                    x = i * (800 / (num_points - 1)) if num_points > 1 else 400
                    y = 180 - ((h.value - lowest) / spread * 160)
                    points.append(
                        {
                            "x": x,
                            "y": y,
                            "success": h.success,
                            "latency": h.value,
                            "shown": shown(h.value) if spelled else None,
                            "timestamp": h.at,
                        }
                    )

            chart_data["points"] = points

            # Build smooth Bezier curve path
            curve_points = []
            for i, point in enumerate(points):
                if i == 0:
                    curve_points.append(f"M {point['x']},{point['y']}")
                else:
                    prev_point = points[i - 1]
                    cp1_x = prev_point["x"] + (point["x"] - prev_point["x"]) * 0.5
                    cp1_y = prev_point["y"]
                    cp2_x = prev_point["x"] + (point["x"] - prev_point["x"]) * 0.5
                    cp2_y = point["y"]
                    curve_points.append(
                        f"C {cp1_x},{cp1_y} {cp2_x},{cp2_y} {point['x']},{point['y']}"
                    )

            chart_data["curve_path"] = " ".join(curve_points)

            # Calculate EXACT Bezier curve path length
            # We need to account for the curve, not just straight lines between points
            path_length = 0.0
            for i in range(1, len(points)):
                prev_point = points[i - 1]
                curr_point = points[i]

                # Control points for this Bezier segment
                cp1_x = prev_point["x"] + (curr_point["x"] - prev_point["x"]) * 0.5
                cp1_y = prev_point["y"]
                cp2_x = prev_point["x"] + (curr_point["x"] - prev_point["x"]) * 0.5
                cp2_y = curr_point["y"]

                # Approximate Bezier curve length using control polygon method
                # Length is approximately the average of the chord and control polygon lengths
                # Chord length (straight line from prev to curr)
                dx_chord = curr_point["x"] - prev_point["x"]
                dy_chord = curr_point["y"] - prev_point["y"]
                chord_length = (dx_chord * dx_chord + dy_chord * dy_chord) ** 0.5

                # Control polygon length (prev -> cp1 -> cp2 -> curr)
                dx1 = cp1_x - prev_point["x"]
                dy1 = cp1_y - prev_point["y"]
                leg1 = (dx1 * dx1 + dy1 * dy1) ** 0.5

                dx2 = cp2_x - cp1_x
                dy2 = cp2_y - cp1_y
                leg2 = (dx2 * dx2 + dy2 * dy2) ** 0.5

                dx3 = curr_point["x"] - cp2_x
                dy3 = curr_point["y"] - cp2_y
                leg3 = (dx3 * dx3 + dy3 * dy3) ** 0.5

                polygon_length = leg1 + leg2 + leg3

                # Approximate curve length as average of chord and polygon
                segment_length = (chord_length + polygon_length) / 2.0
                path_length += segment_length

            # Add 10% safety margin to ensure animation completes fully
            chart_data["path_length"] = path_length * 1.1

            # Y-axis labels
            chart_data["labels"]["y_axis"]["max"] = {
                "value": highest,
                "text": shown(highest),
                "y": 15,
            }
            chart_data["labels"]["y_axis"]["middle"] = {
                "value": (highest + lowest) / 2,
                "text": shown((highest + lowest) / 2),
                "y": 105,
            }
            chart_data["labels"]["y_axis"]["min"] = {
                "value": lowest,
                "text": shown(lowest),
                "y": 195,
            }

            # X-axis labels (ISO timestamps - template will format using user settings)
            if len(points_in) > 0:
                chart_data["labels"]["x_axis"]["start"] = {
                    "time": points_in[0].at,
                    "x": 10,
                }
                chart_data["labels"]["x_axis"]["middle"] = {
                    "time": points_in[len(points_in) // 2].at,
                    "x": 400,
                }
                chart_data["labels"]["x_axis"]["end"] = {
                    "time": points_in[-1].at,
                    "x": 790,
                }
    return chart_data
