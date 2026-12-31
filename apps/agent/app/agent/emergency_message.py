"""What an agent that watches its server says: the words, and the webhook's fields.

Nobody knows who reads a message, so it holds no more of a check than a viewer of the
server is shown: the host of its target, and what kind of failure its error was.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from app.shared import ssrf
from app.shared.check_error import CheckFailureKind, shown_kind
from app.shared.credential_mask import mask_url_paths
from app.shared.log_redaction import scrub_text
from app.shared.playwright_names import EXCEPTION_NAMES

# The most of a check's error a message carries, and the most checks it names.
_LONGEST_ERROR = 300
_MOST_NAMED = 50
_LONGEST_NAME = 200

# What a message is about.
type Event = Literal[
    "server_unreachable",
    "server_cannot_alert",
    "more_checks_failing",
    "server_back",
    "test",
]


@dataclass(frozen=True)
class Failing:
    """A check of this agent whose newest result is a failure."""

    check_id: str
    name: str
    check_type: str | None
    target: str | None
    error: str | None
    # The first failure in a row this agent saw since it started.
    since: datetime


@dataclass(frozen=True)
class Message:
    """One message, for every way of telling."""

    event: Event
    subject: str
    text: str
    at: datetime
    # What the webhook is sent.
    fields: dict[str, Any]


@dataclass(frozen=True)
class Sender:
    """Whose message it is."""

    agent_id: str
    agent_name: str


def plain(text: object, longest: int = _LONGEST_NAME) -> str:
    """`text` on one line, cut: a name can hold anything."""
    line = "".join(c if c.isprintable() else " " for c in str(text))
    return line if len(line) <= longest else line[: longest - 3] + "..."


def failing_from(result: dict[str, Any], since: datetime) -> Failing:
    """What a message says of a failed result."""
    kind = result.get("check_type")
    return Failing(
        check_id=str(result.get("check_id") or ""),
        name=plain(result.get("display_name")),
        check_type=str(kind) if kind else None,
        target=_hosts(result),
        error=plain(_shown_error(result), _LONGEST_ERROR) or None,
        since=since,
    )


def _at(moment: datetime) -> str:
    return f"{moment.astimezone(UTC):%Y-%m-%d %H:%M} UTC"


def _number_of(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _line(check: Failing) -> str:
    about = ", ".join(part for part in (check.check_type, check.target) if part)
    said = f"- {check.name}"
    if about:
        said += f" ({about})"
    if check.error:
        said += f": {check.error}"
    return f"{said}, since {_at(check.since)}"


def _list(checks: Sequence[Failing]) -> list[str]:
    lines = [_line(check) for check in checks[:_MOST_NAMED]]
    if len(checks) > _MOST_NAMED:
        lines.append(f"- and {len(checks) - _MOST_NAMED} more")
    return lines


def _failing_now(checks: Sequence[Failing], *, listed: bool) -> list[str]:
    of = "the checks it is told to name" if listed else "this agent's own checks"
    if not checks:
        return [f"None of {of} fails now."]
    verb = "fails" if len(checks) == 1 else "fail"
    return [f"{len(checks)} of {of} {verb} now:", *_list(checks)]


def _message(
    event: Event,
    sender: Sender,
    subject: str,
    lines: Sequence[str],
    now: datetime,
    **fields: Any,
) -> Message:
    """A message with the fields every one has. Those the server's own webhook sends
    too are named and written the same way."""
    text = "\n".join(lines)
    subject = plain(subject)
    good = event in ("server_back", "test")
    return Message(
        event=event,
        subject=f"[LuxSwirl] {subject}",
        text=text,
        at=now,
        fields={
            "source": "luxswirl-agent",
            "event": event,
            "subject": subject,
            "text": text,
            "check_name": "LuxSwirl",
            "agent_id": sender.agent_id,
            "agent_name": sender.agent_name,
            "status": "success" if good else "error",
            "success": good,
            "is_recovery": event == "server_back",
            "is_test": event == "test",
            "timestamp": now.isoformat(),
            "error_message": None,
            "since": None,
            "until": None,
            "failing_count": 0,
            "failing_checks": [],
        }
        | fields,
    )


def _checks_fields(
    checks: Sequence[Failing], fresh: Collection[str] = ()
) -> dict[str, Any]:
    return {
        "failing_count": len(checks),
        "failing_checks": [
            {
                "check_id": check.check_id,
                "check_name": check.name,
                "check_type": check.check_type,
                "target": check.target,
                "error_message": check.error,
                "failing_since": check.since.isoformat(),
                "is_new": check.check_id in fresh,
            }
            for check in checks[:_MOST_NAMED]
        ],
    }


def outage_message(
    sender: Sender,
    *,
    can_reach: bool,
    since: datetime,
    why: Sequence[str],
    failing: Sequence[Failing],
    listed: bool,
    now: datetime,
) -> Message:
    """The one message an outage of the server gets as it begins."""
    said = "; ".join(plain(reason) for reason in why)
    if can_reach:
        subject = f"LuxSwirl cannot send alerts, since {_at(since)}"
        lines = [
            f"The LuxSwirl server answers its agent {sender.agent_name}, and has said "
            f"since {_at(since)} that it cannot tell anybody of an outage: {said}."
        ]
    else:
        subject = f"{sender.agent_name} cannot reach LuxSwirl, since {_at(since)}"
        lines = [
            f"The agent {sender.agent_name} has had no good answer from its LuxSwirl "
            f"server since {_at(since)}. At the last try {said}."
        ]
    lines += [
        "Until that is over, do not count on LuxSwirl to tell you of anything.",
        "",
        *_failing_now(failing, listed=listed),
        "",
        "What fails later is told at most every 30 minutes, and one message says when "
        "this is over. What other agents see is not known here.",
    ]
    return _message(
        "server_cannot_alert" if can_reach else "server_unreachable",
        sender,
        subject,
        lines,
        now,
        since=since.isoformat(),
        error_message=said,
        **_checks_fields(failing, {check.check_id for check in failing}),
    )


def more_message(
    sender: Sender,
    *,
    can_reach: bool,
    since: datetime,
    failing: Sequence[Failing],
    fresh: Collection[str],
    now: datetime,
) -> Message:
    """What fails since the last message, while the outage goes on."""
    new = [check for check in failing if check.check_id in fresh]
    known = [check for check in failing if check.check_id not in fresh]
    state = "cannot send alerts" if can_reach else "cannot be reached"
    lines = [
        f"Seen by the agent {sender.agent_name} while LuxSwirl {state} "
        f"(since {_at(since)}).",
        "",
        "Failing since the last message:",
        *_list(new),
    ]
    if known:
        lines += ["", "Still failing:", *_list(known)]
    return _message(
        "more_checks_failing",
        sender,
        f"{_number_of(len(new), 'more check')} failing at {sender.agent_name}",
        lines,
        now,
        since=since.isoformat(),
        error_message=f"LuxSwirl {state}",
        # The new ones first: a list is cut at its end.
        **_checks_fields([*new, *known], fresh),
    )


def back_message(
    sender: Sender,
    *,
    since: datetime,
    until: datetime,
    admitted: bool,
    can_alert: bool,
    failing: Sequence[Failing],
    listed: bool,
    now: datetime,
) -> Message:
    """The one message that says that the outage is over; `can_alert` when the server
    says of itself that it can send alerts, which an older one does not."""
    if admitted:
        said = ", and says that it can send alerts" if can_alert else ""
        lines = [
            f"LuxSwirl answers its agent {sender.agent_name} again{said}. It could not "
            f"be counted on from {_at(since)} to {_at(until)}.",
            "The agent now sends it what it found meanwhile, and LuxSwirl's own alerts "
            "go on.",
        ]
    else:
        lines = [
            f"LuxSwirl answers its agent {sender.agent_name} again, and does not admit "
            f"it. It could not be counted on from {_at(since)} to {_at(until)}.",
            "This agent does not watch LuxSwirl until it is admitted again.",
        ]
    lines += ["", *_failing_now(failing, listed=listed)]
    return _message(
        "server_back",
        sender,
        "LuxSwirl is back",
        lines,
        now,
        since=since.isoformat(),
        until=until.isoformat(),
        **_checks_fields(failing),
    )


def trial_message(sender: Sender, *, every_days: int, now: datetime) -> Message:
    """A message that shows that this way works."""
    lines = [
        f"This is a test. The agent {sender.agent_name} watches LuxSwirl, and tells you "
        "here when it cannot reach it for 5 minutes, or when LuxSwirl cannot send "
        "alerts.",
        "Nothing is wrong now.",
    ]
    if every_days:
        lines.append(
            f"The next test comes in {_number_of(every_days, 'day')}. When none comes, "
            "look at the agent on LuxSwirl's Alerting page."
        )
    return _message(
        "test", sender, f"Test from the agent {sender.agent_name}", lines, now
    )


def _hosts(result: dict[str, Any]) -> str | None:
    """The hosts a result's target names, and nothing else of it: the rest can hold a
    credential. What names no host with certainty is not shown."""
    target = str(result.get("target") or "")
    if "://" not in target and re.search(r"[@=\s]", target):
        return "***"
    database = result.get("check_type") in ("mysql", "postgres")
    try:
        return ", ".join(ssrf.extract_hosts(target, database=database)) or None
    except ssrf.UnallowableTargetError:
        return None


def _shown_error(result: dict[str, Any]) -> str:
    """A result's error for a reader who may not be allowed the check whole: what a
    viewer of the server is shown.

    The label of the kind the check named, since the error's text quotes what the target
    answered; a script's is the type of what failed alone, as it quotes the pages the
    script opened. One with neither has its target and each URL cut to the host, then
    every credential masked."""
    error = str(result.get("error") or "")
    if not error:
        return error
    label = shown_kind(result.get("error_kind"))
    metrics = result.get("metrics")
    section = metrics.get("synthetic") if isinstance(metrics, dict) else None
    if result.get("check_type") == "synthetic" or section is not None:
        if result.get("error_kind") == CheckFailureKind.AGENT_NO_PROCESS and label:
            return label
        kind = section.get("error_type") if isinstance(section, dict) else None
        said = "Synthetic check failed"
        return f"{said}: {kind}" if str(kind) in EXCEPTION_NAMES else said
    if label:
        return label
    if target := str(result.get("target") or ""):
        scheme, url, _ = target.partition("://")
        shown = _hosts(result) or "***"
        # A longer URL goes on after it, and is cut below as the URL it still is.
        error = error.replace(target, f"{scheme}://{shown}/..." if url else shown)
    return mask_url_paths(scrub_text(error))
