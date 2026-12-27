"""Form field sets for the check create / update / clone panels.

All three panels post the same wide field set — the previous shape declared it
three times as ~25 `Annotated[..., Form()]` parameters per handler, then
re-packed each into a dict by hand. Declaring it once here keeps the routers to
HTTP plumbing and makes it impossible for the three to drift apart.

Each dataclass is `kw_only` so a subclass can make an inherited field required
(a required field after a defaulted one is otherwise a dataclass error), and
`as_dict()` hands the view service the same mapping it already takes.
"""

import json
import re
from dataclasses import asdict, dataclass
from itertools import zip_longest
from typing import Annotated, Any
from uuid import UUID

from fastapi import Form
from pydantic import BeforeValidator

from app.core.query_params import empty_to_none

# An unselected dropdown posts "" — normalize to None before UUID validation,
# mirroring the query-param filters.
OptionalIdForm = Annotated[UUID | None, BeforeValidator(empty_to_none), Form()]


def _status_rule(typed: str | None) -> dict[str, Any]:
    """The Expected Status field as the one or the several statuses it names. What
    is neither goes on as typed, for the check's schema to refuse."""
    entries = [entry for entry in re.split(r"[,\s]+", typed or "") if entry]
    if len(entries) == 1 and entries[0].isdecimal():
        return {"expected_status": int(entries[0]), "accepted_statuses": None}
    return {"expected_status": None, "accepted_statuses": entries or None}


def _assertions(
    on: list[str] | None,
    query: list[str] | None,
    op: list[str] | None,
    value: list[str] | None,
) -> list[dict[str, Any]] | None:
    """The assertion rows, each posted as one of each field; None for none. A row cut
    short goes on as it is, for the check's schema to refuse."""
    # The page's rows and the queries' are never posted together: one type has each.
    subject = "query" if query else "on"
    rows = zip_longest(query or on or (), op or (), value or ())
    return [{subject: s, "op": o, "value": v} for s, o, v in rows] or None


def _params(typed: str | None) -> Any:
    """The Parameters field's JSON; None for none. What is no JSON goes on as typed, for
    the check's schema to refuse."""
    if not (typed or "").strip():
        return None
    try:
        return json.loads(typed or "")
    except ValueError:
        return typed


def _headers(typed: str | None) -> dict[str, str] | None:
    """The Headers field's lines, each a header; None for none. One with no colon goes
    on as a header with no name, for the check's schema to refuse: it may be the rest of
    a value, which a name would show to viewers. One named twice goes on as its
    values joined, as HTTP reads them: cookies by a semicolon, any other by a comma."""
    found: dict[str, str] = {}
    for line in filter(str.strip, (typed or "").splitlines()):
        name, colon, value = (part.strip() for part in line.partition(":"))
        name = name if colon else ""
        between = "; " if name.lower() == "cookie" else ", "
        found[name] = f"{found[name]}{between}{value}" if name in found else value
    return found or None


@dataclass(kw_only=True)
class CheckFormFields:
    """The fields that are optional on every check panel.

    The identifying fields (agent, type, name, target, interval) are NOT here:
    a dataclass subclass cannot make an inherited defaulted field required
    again — redeclaring it leaves the base's default in place — so each panel
    declares its own required set below.
    """

    enabled: Annotated[bool, Form()] = False
    # One field a tag, posted once the tags are changed; one blank field clears them.
    tags: Annotated[list[str] | None, Form()] = None
    http_method: Annotated[str | None, Form()] = None
    # One code, or several codes and classes: "200", "200, 401, 3xx".
    expected_status: Annotated[str | None, Form()] = None
    # What the check asserts of the page, or of what a query finds, one of each a row.
    assertion_on: Annotated[list[str] | None, Form()] = None
    assertion_query: Annotated[list[str] | None, Form()] = None
    assertion_op: Annotated[list[str] | None, Form()] = None
    assertion_value: Annotated[list[str] | None, Form()] = None
    # `Name: value`, one a line.
    headers: Annotated[str | None, Form()] = None
    body: Annotated[str | None, Form()] = None
    connect_to: Annotated[str | None, Form()] = None
    json_path: Annotated[str | None, Form()] = None
    expected_value: Annotated[str | None, Form()] = None
    script_code: Annotated[str | None, Form()] = None
    # A shared script, run in place of the check's own.
    script_ref: Annotated[str | None, Form()] = None
    # A JSON object.
    script_params: Annotated[str | None, Form()] = None
    # One a ticked box; a blank one says the form shows them.
    script_secrets: Annotated[list[str] | None, Form()] = None
    # None, not a default_factory: FastAPI reads the dataclass default
    # verbatim, and a factory sentinel fails list validation. as_dict()
    # hands the view service the empty list it expects.
    alert_ids: Annotated[list[UUID] | None, Form()] = None
    # The global alerts the panel showed, ticked or not: one made since the
    # panel opened is not among them, so saving never switches it off.
    offered_global_ids: Annotated[list[UUID] | None, Form()] = None
    assignment_mode: Annotated[str, Form()] = "manual"
    agent_selector: Annotated[str | None, Form()] = None
    record_type: Annotated[str | None, Form()] = None
    nameserver: Annotated[str | None, Form()] = None
    port: Annotated[str | None, Form()] = None
    expect_value: Annotated[str | None, Form()] = None
    connection_string: Annotated[str | None, Form()] = None
    query: Annotated[str | None, Form()] = None
    description: Annotated[str, Form()] = ""
    timeout_seconds: Annotated[str, Form()] = ""
    verify_ssl: Annotated[bool, Form()] = True
    # None when the form shows no such box: its type has no answer to keep.
    keep_failed_answer: Annotated[bool | None, Form()] = None
    # None when the form shows no such box: its type is not tcp.
    tls: Annotated[bool | None, Form()] = None
    retry_attempts: Annotated[str, Form()] = ""
    retry_interval_seconds: Annotated[str, Form()] = ""
    resend_notification_after: Annotated[str, Form()] = ""
    latency_warn_ms: Annotated[str, Form()] = ""
    latency_fail_ms: Annotated[str, Form()] = ""
    depends_on_check_id: OptionalIdForm = None

    def as_dict(self) -> dict[str, Any]:
        """The field mapping the view services take."""
        fields = asdict(self)
        fields |= _status_rule(self.expected_status)
        fields["assertions"] = _assertions(
            fields.pop("assertion_on"),
            fields.pop("assertion_query"),
            fields.pop("assertion_op"),
            fields.pop("assertion_value"),
        )
        fields["headers"] = _headers(self.headers)
        fields["script_params"] = _params(self.script_params)
        fields["script_secrets"] = [n for n in self.script_secrets or () if n] or None
        if self.script_ref and self.script_code:
            # Chosen, it takes the place of the one typed.
            fields["script_code"] = ""
        fields["alert_ids"] = fields["alert_ids"] or []
        fields["offered_global_ids"] = fields["offered_global_ids"] or []
        return fields


@dataclass(kw_only=True)
class CheckCreateFields(CheckFormFields):
    """POST /checks/create — the agent and type are required; name and target
    are filled in by the panel (a bulk import posts neither)."""

    agent_id: Annotated[UUID, Form()]
    check_type: Annotated[str, Form()]
    display_name: Annotated[str, Form()] = ""
    target: Annotated[str, Form()] = ""
    interval: Annotated[int, Form()] = 60


@dataclass(kw_only=True)
class CheckUpdateFields(CheckFormFields):
    """POST /checks/{id}/update — the panel always posts the identifying fields."""

    check_type: Annotated[str, Form()]
    display_name: Annotated[str, Form()]
    target: Annotated[str, Form()]
    interval: Annotated[int, Form()]


@dataclass(kw_only=True)
class CheckCloneFields(CheckFormFields):
    """POST /checks/{id}/clone — a clone names its target agent and new name."""

    agent_id: Annotated[UUID, Form()]
    check_type: Annotated[str, Form()]
    display_name: Annotated[str, Form()]
    target: Annotated[str, Form()]
    interval: Annotated[int, Form()] = 60
