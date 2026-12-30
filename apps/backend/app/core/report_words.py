"""The words of a summary report: its mail and the pages say the same."""

from collections.abc import Iterable
from datetime import datetime

from app.core.maintenance_schedule import read_time_zone
from app.models.enum_model import ReportedState
from app.schemas.summary_report_schema import (
    MAX_LISTED,
    ReportContent,
    ReportedCheck,
    ReportedPeriod,
)

STATE_WORDS = {
    ReportedState.DOWN: "Down",
    ReportedState.NEVER: "Never reported",
    ReportedState.SILENT: "Silent",
    ReportedState.DEGRADED: "Slow",
    ReportedState.LATE: "Late",
    ReportedState.WAITING: "Waits for its next call",
    ReportedState.UP: "Up",
    ReportedState.DISABLED: "Switched off",
}
# Each state's colour in the mail, dark enough to read on white.
STATE_COLOURS = {
    ReportedState.DOWN: "#b91c1c",
    ReportedState.NEVER: "#b45309",
    ReportedState.SILENT: "#b45309",
    ReportedState.DEGRADED: "#a16207",
    ReportedState.LATE: "#a16207",
    ReportedState.WAITING: "#4b5563",
    ReportedState.UP: "#15803d",
    ReportedState.DISABLED: "#4b5563",
}


def counted(number: int, noun: str) -> str:
    """`3 checks`, `1 check`."""
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def lasting(seconds: int) -> str:
    """How long, in its two largest units."""
    if seconds < 60:
        return f"{seconds} s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def moment(at: datetime, time_zone: str) -> str:
    """A moment in the report's time zone, UTC where that is not known here."""
    try:
        local = at.astimezone(read_time_zone(time_zone))
    except ValueError:
        local = at.astimezone(read_time_zone("UTC"))
    return f"{local:%a} {local.day} {local:%b %Y %H:%M}"


def uptime(period: ReportedPeriod) -> str:
    """`99.5% up`; no result says so."""
    if period.uptime_percent is None:
        return "no result"
    return f"{period.uptime_percent:g}% up"


def did(period: ReportedPeriod) -> str:
    """A period in words: `99.5% up, 2 outages, 1 h 5 min down`."""
    if not period.outages:
        if period.uptime_percent is None:
            return uptime(period)
        return f"{uptime(period)}, no outage"
    return (
        f"{uptime(period)}, {counted(period.outages, 'outage')}, "
        f"{lasting(period.downtime_seconds)} down"
    )


def state_line(content: ReportContent) -> str:
    """How many checks stand how: `2 down, 38 up`."""
    return ", ".join(
        f"{content.states[state]:,} {STATE_WORDS[state].lower()}"
        for state in ReportedState
        if content.states.get(state)
    )


def subject(content: ReportContent) -> str:
    return (
        f"{content.frequency.value.capitalize()} report: {content.name} - "
        f"{content.headline}"
    )


def left_out(content: ReportContent) -> str | None:
    """What the list leaves out, said below it."""
    if not content.unlisted:
        return None
    return (
        f"The worst {MAX_LISTED} are listed; {counted(content.unlisted, 'more check')} "
        "did better and are left out."
    )


def not_known(content: ReportContent) -> list[str]:
    """What the figures do not say, and since when."""
    said = []
    if content.outages_known_since > content.since:
        since = moment(content.outages_known_since, content.time_zone)
        said.append(
            f"Outages and time down are counted since {since} alone: older results are "
            "no longer kept, or were too many to read. Uptime is of the whole time."
        )
    if content.total and content.overall_before is None:
        said.append(
            "The time before is not compared: its results are no longer kept, or were "
            "too many to read."
        )
    return said


def _check_lines(check: ReportedCheck) -> Iterable[str]:
    yield f"- {check.name}: {STATE_WORDS[check.state]}"
    yield f"  {did(check.period)}"
    if check.before is not None and check.before != check.period:
        yield f"  before: {did(check.before)}"


def as_text(content: ReportContent) -> str:
    """The mail's text part."""
    zone = content.time_zone
    lines = [
        f"{content.name}: {content.headline}",
        "",
        f"About: {content.about}",
        f"From {moment(content.since, zone)} to {moment(content.made_at, zone)} ({zone})",
        "",
        "NEEDS A LOOK",
    ]
    if not content.needs_a_look:
        lines += ["Nothing." if content.total else "It is about no check at all."]
    for need in content.needs_a_look:
        lines += ["", f"{need.title} ({need.count:,})"]
        lines += [f"- {check.name}: {check.says}" for check in need.checks]
        if need.unnamed:
            lines.append(f"  and {need.unnamed:,} more")
    if content.total:
        lines += [
            "",
            f"ALL {counted(content.total, 'CHECK').upper()}",
            state_line(content),
            did(content.overall),
        ]
        if content.overall_before is not None:
            lines.append(f"before: {did(content.overall_before)}")
        lines += ["", "THE WORST FIRST"]
        for check in content.checks:
            lines += _check_lines(check)
        if (said := left_out(content)) is not None:
            lines += ["", said]
    for said in not_known(content):
        lines += ["", said]
    lines += [
        "",
        "--",
        "Sent by LuxSwirl. It comes in a quiet week too: when it stops coming, look why.",
    ]
    return "\n".join(lines)
