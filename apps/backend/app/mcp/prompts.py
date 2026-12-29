"""The prompts a client lists for its person: ready-made questions, each naming the
tools that answer it and the order to ask them in.

A prompt is text alone and reads nothing: the assistant it is given to calls the tools,
each under its own gate. One is offered to a token that may call every tool it needs
(`PROMPT_TOOLS` in the registry).
"""

from collections.abc import Callable

from mcp.types import Prompt, PromptArgument

from app.mcp.context import get_base_url
from app.mcp.tools._base import text_arg
from app.mcp.validators import MCPValidationError
from app.schemas.insight_schema import MAX_HOURS

# A check's name, or its id, as a person types it.
_CHECK_LENGTH = 255
_CHECK = PromptArgument(
    name="check", description="A check's name or id. Every check when left out."
)

ALL_PROMPTS: list[Prompt] = [
    Prompt(
        name="triage_outage",
        title="Triage an outage",
        description=(
            "What is down, since when and why, and whether anybody was told of it."
        ),
        arguments=[_CHECK],
    ),
    Prompt(
        name="morning_report",
        title="Morning report",
        description="What happened overnight, and what still needs a look.",
        arguments=[
            PromptArgument(
                name="hours",
                description=f"How many hours back, 1-{MAX_HOURS}. 24 when left out.",
            )
        ],
    ),
    Prompt(
        name="set_up_email_alerts",
        title="Set up email alerts",
        description=(
            "Have LuxSwirl send an email when something goes down: a provider, a test "
            "message, and the alerts that use it."
        ),
    ),
    Prompt(
        name="why_was_nobody_told",
        title="Why was nobody told?",
        description=(
            "What kept an outage's notification from going out, and how to put it right."
        ),
        arguments=[_CHECK],
    ),
]

_HONEST = (
    "Say what the answers do not show instead of guessing. Change nothing unless I ask."
)


def _about(arguments: dict[str, str]) -> str:
    """The sentence that names the check asked about, none when no check was."""
    check = text_arg(arguments.get("check"), "check", max_length=_CHECK_LENGTH)
    if check is None:
        return ""
    return (
        f' It is about the check "{check}": list_checks with `search` finds its id '
        "when that is a name."
    )


def _hours(arguments: dict[str, str]) -> int:
    """The hours asked for: a prompt's arguments are all text."""
    value = text_arg(arguments.get("hours"), "hours", max_length=10)
    if value is None:
        return 24
    if not (value.isascii() and value.isdecimal() and 1 <= int(value) <= MAX_HOURS):
        raise MCPValidationError(f"hours must be a whole number from 1 to {MAX_HOURS}")
    return int(value)


def _triage_outage(arguments: dict[str, str]) -> str:
    return (
        f"Something monitored by LuxSwirl may be down.{_about(arguments)} Find out what "
        "is wrong, in this order:\n"
        "1. fleet_health: what is down, flapping, slow or silent now, and which agents "
        "are offline.\n"
        "2. what_happened: when each outage began, its error, and what was sent about "
        "it.\n"
        "3. explain_alerts for each check that is down, the longest outages first and "
        "at most five: whether anybody is told of it, and what holds it back.\n"
        "Then tell me, in a few lines: what is down now and since when; the likely "
        "cause, taking checks that failed together, or behind one agent, as one "
        "problem; who was told, and who was not and why; and what to do next. "
        f"{_HONEST}"
    )


def _morning_report(arguments: dict[str, str]) -> str:
    hours = _hours(arguments)
    return (
        f"Give me a morning report from LuxSwirl on the last {hours} hours:\n"
        f"1. what_happened with hours {hours}: the outages, and what was sent about "
        "them.\n"
        "2. fleet_health: what still needs a look.\n"
        "3. alerting_health: whether the next outage would be told.\n"
        "Write it to be read in a minute: first one line that says whether all is well; "
        "then what is still wrong; then what broke and came back, grouped, with how "
        "long each lasted; then anything that would keep us from being told. Leave out "
        f"a part that has nothing in it. {_HONEST}"
    )


def _set_up_email_alerts(arguments: dict[str, str]) -> str:
    return (
        "Help me have LuxSwirl email us when something goes down.\n"
        "1. alerting_health and list_notification_providers: what is there already. "
        "Use an email provider that works instead of making a second one.\n"
        "2. When there is none, ask me for the mail server, the sender and who is to "
        "be told; list_notification_provider_types names the fields. A password typed "
        "here stays in this conversation, so offer me the web page first: Settings > "
        f"Notifications at {get_base_url()}. Else create it with "
        "create_notification_provider.\n"
        "3. test_notification_provider, and ask me whether the message arrived before "
        "you go on.\n"
        "4. list_alerts: which alerts there are and whom they notify. "
        "add_starter_alerts makes the ones an install should have and has none of; "
        "set_alert_providers has an alert notify the new provider beside those it has. "
        "Tell me what you are about to change, and wait for my yes.\n"
        "5. alerting_health again: tell me whether an outage would now reach us, and "
        "what still stands in the way."
    )


def _why_was_nobody_told(arguments: dict[str, str]) -> str:
    return (
        f"There was an outage and nobody was told.{_about(arguments)} Find out why:\n"
        "1. what_happened: find the outage, what was sent about it, and what a "
        "maintenance window held (held_by, held). Ask me which one I mean when several "
        "fit.\n"
        "2. explain_alerts for its check: each alert that covers it and what holds it "
        "back, and in not_covering those that leave it out and why.\n"
        "3. list_notification_logs for that check: what was tried, and how it failed.\n"
        "4. alerting_health: whether anybody would be told of any outage at all.\n"
        "Then tell me the one reason that kept this outage quiet, what you saw that "
        "shows it, and the smallest change that would have had it told. "
        f"{_HONEST}"
    )


# Each prompt's text, written from its arguments.
WRITERS: dict[str, Callable[[dict[str, str]], str]] = {
    "triage_outage": _triage_outage,
    "morning_report": _morning_report,
    "set_up_email_alerts": _set_up_email_alerts,
    "why_was_nobody_told": _why_was_nobody_told,
}
