"""
Import/Export schemas — extracted from import_export_router.

Pydantic models for the bulk import/export endpoints. Lives in schemas/ per
the layered architecture standard (no BaseModel subclasses inside routers).
"""

from typing import TYPE_CHECKING, Annotated, Any, Self
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models.enum_model import AssignmentMode, DnsRecordType, HttpMethod
from app.schemas.base_schema import CheckTagList, EncryptedText, StorableText
from app.schemas.check_assertion_schema import AssertionsField, StoredAssertions
from app.schemas.check_schema import (
    PORT_DESCRIPTION,
    AcceptedStatusesField,
    AgentSelector,
    BodyField,
    CheckCreate,
    ConnectToField,
    DnsRecordTypeField,
    HeadersField,
    HttpMethodField,
    KeepFailedAnswer,
    LatencyFailMs,
    LatencyWarnMs,
    ScriptParamsField,
    ScriptRefField,
    ScriptSecretsField,
    StoredDescription,
    StoredSelector,
    StoredTags,
    TcpTls,
)
from app.schemas.check_type_schema import AgentCheckType
from app.shared.secret_reference import Origin, refers_alone

if TYPE_CHECKING:
    from app.models.check_model import Check

# The settings an entry may leave out, kept as they are when it does: an export
# made before they were in it still imports, and changes only what it names. One it
# names as null is cleared.
OPTIONAL_SETTINGS = (
    "http_method",
    "expected_status",
    "accepted_statuses",
    "assertions",
    "keep_failed_answer",
    "headers",
    "body",
    "connect_to",
    "tls",
    "json_path",
    "expected_value",
    "retry_interval_seconds",
    "resend_notification_after",
    "latency_warn_ms",
    "latency_fail_ms",
    "verify_ssl",
    "record_type",
    "nameserver",
    "port",
    "expect_value",
    "connection_string",
    "query",
    "script_code",
    "script_ref",
    "script_params",
    "script_secrets",
)

# Of those, the ones every check holds: replacing a check never clears one.
_NEVER_CLEARED = frozenset({"retry_interval_seconds"})

# The other settings, by the name an entry gives each and the check's own name for it.
_NAMED_SETTINGS = {
    "timeout": "timeout_seconds",
    "retry_attempts": "retry_attempts",
    "enabled": "enabled",
    "description": "description",
    "tags": "tags",
}


LeftOut = Annotated[
    list[Annotated[StorableText, Field(max_length=300)]] | None,
    Field(
        max_length=51,
        description="What the export left out, since it holds a credential: `body`, or "
        "`headers.<name>`. A check replaced keeps what it has of these; a new one is "
        "refused until the entry gives them and drops this field",
    ),
]


_WAS_LEFT_OUT = (
    "was left out of the export, since it holds a credential: write it into the "
    "entry, or export with credentials"
)


def _origin(target: str) -> str:
    """Where `target` connects, to compare with another; the text itself for one that
    does not read as a URL."""
    try:
        url = httpx.URL(target)
        return str(Origin.of(url.scheme, url.host, url.port))
    except httpx.InvalidURL, ValueError:
        return target


class CheckExport(BaseModel):
    """Check import format: an entry of the export, held to what an import takes.

    A field it does not name is refused, so an entry carrying a setting the
    import cannot take is that entry's error, never a check made without it.
    """

    # Stripped as CheckCreate strips: a surrogate in any text is refused here.
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: StorableText
    check_type: AgentCheckType
    target: EncryptedText
    interval: int = Field(default=60, description="Interval in seconds")
    uses_agent_interval: bool = Field(
        default=False,
        description="The check runs at its agent's interval; `interval` is then not "
        "the check's own",
    )
    timeout: int = Field(default=5, description="Timeout in seconds")
    retry_attempts: int = Field(default=2, description="Number of retry attempts")
    enabled: bool = Field(default=True, description="Whether check is enabled")
    description: StorableText | None = Field(default=None, max_length=1000)
    http_method: HttpMethodField = None
    expected_status: int | None = None
    accepted_statuses: AcceptedStatusesField = None
    assertions: AssertionsField = None
    keep_failed_answer: KeepFailedAnswer = None
    headers: HeadersField = None
    body: BodyField = None
    connect_to: ConnectToField = None
    left_out: LeftOut = None
    tls: TcpTls = None
    json_path: StorableText | None = None
    expected_value: StorableText | None = None
    tags: CheckTagList | None = None
    retry_interval_seconds: int | None = Field(
        default=None, description="Seconds between retries"
    )
    resend_notification_after: int | None = Field(
        default=None, description="Failures before a notification is sent again"
    )
    latency_warn_ms: LatencyWarnMs = None
    latency_fail_ms: LatencyFailMs = None
    verify_ssl: bool | None = Field(
        default=None, description="Verify SSL certificates (http, json)"
    )
    record_type: DnsRecordTypeField = None
    nameserver: StorableText | None = Field(default=None, description="DNS nameserver")
    port: int | None = Field(default=None, description=PORT_DESCRIPTION)
    expect_value: StorableText | None = Field(
        default=None, description="Expected DNS answer"
    )
    connection_string: StorableText | None = Field(
        default=None, description="Database connection string (mysql, postgres)"
    )
    query: StorableText | None = Field(
        default=None, description="SQL query (mysql, postgres)"
    )
    script_code: StorableText | None = Field(
        default=None, description="Synthetic script"
    )
    script_ref: ScriptRefField = None
    script_params: ScriptParamsField = None
    script_secrets: ScriptSecretsField = None
    assignment_mode: AssignmentMode | None = Field(
        default=None,
        description="Where the check runs: manual (on the agent imported onto), "
        "replicate or distribute (on the agents its selector reaches)",
    )
    agent_selector: AgentSelector | None = Field(
        default=None, description="The agents a replicate or distribute check reaches"
    )
    depends_on: StorableText | None = Field(
        default=None,
        description="Name of the check, on the agent imported onto, this one depends on",
    )
    depends_on_check_id: UUID | None = Field(
        default=None, description="Id of another agent's check this one depends on"
    )

    @model_validator(mode="after")
    def _placement_whole(self) -> Self:
        manual = self.assignment_mode in (None, AssignmentMode.MANUAL)
        if manual and self.agent_selector is not None:
            raise ValueError("A manual check has no agent_selector")
        if not manual and not self.agent_selector:
            raise ValueError(f"A {self.assignment_mode} check needs an agent_selector")
        return self

    @model_validator(mode="after")
    def _one_parent(self) -> Self:
        if self.depends_on is not None and self.depends_on_check_id is not None:
            raise ValueError("Name depends_on or depends_on_check_id, not both")
        return self

    @model_validator(mode="after")
    def _one_status_rule(self) -> Self:
        if self.expected_status is not None and self.accepted_statuses is not None:
            raise ValueError("Name expected_status or accepted_statuses, not both")
        return self

    def names_parent(self) -> bool:
        """Whether the entry says what its check depends on (nothing included)."""
        return bool({"depends_on", "depends_on_check_id"} & self.model_fields_set)

    def asks_own_interval(self) -> bool:
        """Whether the entry says the check has an interval of its own and names
        none: one that has it keeps it, and any other takes a new check's."""
        named = self.model_fields_set
        return (
            "uses_agent_interval" in named
            and not self.uses_agent_interval
            and "interval" not in named
        )

    def settings(self, *, named_only: bool = False) -> dict[str, Any]:
        """The check's settings, by their create and update names.

        Without `named_only` (a new check) a null is the setting left out, and
        one left out has its default. With it (a check replaced) only what the
        entry names is in it, so the check keeps the rest, and a null it names
        clears the setting: an export writes a setting the check does not have
        as null, so replacing from it restores the check. A check that uses its
        agent's interval has none of its own. A placement is whole, a mode with
        its selector: an entry with no mode, or a null one, names none, and the
        check stays where it is. One with the mode manual leaves the selector the
        replaced check keeps for when its mode is changed back.

        Raises:
            ValueError: With `named_only`, a null for a setting every check has.
        """
        named = self.model_fields_set if named_only else type(self).model_fields.keys()
        settings: dict[str, Any] = {
            "check_type": self.check_type,
            "target": self.target,
        }
        # The two say one thing: how often the check runs.
        if self.uses_agent_interval:
            settings["interval_seconds"] = None
        elif "interval" in named:
            settings["interval_seconds"] = self.interval
        for field, name in _NAMED_SETTINGS.items():
            if field in named:
                settings[name] = getattr(self, field)
        if self.assignment_mode is not None:
            settings["assignment_mode"] = self.assignment_mode
            if not named_only or self.assignment_mode != AssignmentMode.MANUAL:
                settings["agent_selector"] = self.agent_selector
        for name in OPTIONAL_SETTINGS:
            value = getattr(self, name)
            if value is None and named_only and name in named:
                if name in _NEVER_CLEARED:
                    raise ValueError(f"{name}: every check has one, so it is not null")
                settings[name] = None
            elif value is not None:
                settings[name] = value
        return settings

    def _still_out(self) -> list[str]:
        """What the export left out and nobody has written into the entry since."""
        given = {f"headers.{name}".lower() for name in self.headers or {}}
        if self.body:
            given.add("body")
        return [what for what in self.left_out or () if what.lower() not in given]

    def _asks_elsewhere(self, stored: Check) -> bool:
        """Whether the entry has the check it replaces connect somewhere else, or to
        whoever answers there, or run on other agents, which are then sent what it
        sends."""
        named = self.model_fields_set
        mode = stored.assignment_mode or AssignmentMode.MANUAL
        placed = self.assignment_mode is not None and (
            self.assignment_mode != mode
            or (
                mode != AssignmentMode.MANUAL
                and self.agent_selector != stored.agent_selector
            )
        )
        return (
            placed
            or _origin(self.target) != _origin(stored.target)
            or (
                "connect_to" in named and (self.connect_to or None) != stored.connect_to
            )
            or (self.verify_ssl is False and stored.verify_ssl is not False)
        )

    def _kept_unsaid(self, stored: Check) -> list[str]:
        """The credentials of `stored` that replacing it keeps because the entry names
        neither them nor that they were left out. A reference to a secret is none: the
        secret's own rules say where it goes."""
        if self.check_type not in ("http", "json"):
            return []
        unsaid = []
        if "headers" not in self.model_fields_set:
            unsaid = [
                f"headers.{name}"
                for name, value in (stored.headers or {}).items()
                if not refers_alone(value)
            ]
        body = stored.body if "body" not in self.model_fields_set else None
        return [*unsaid, "body"] if body and not refers_alone(body) else unsaid

    def with_kept(self, stored: Check) -> CheckExport:
        """The entry with what its export left out filled in from `stored`, the check it
        replaces: for the address and the agents that check has alone, since whoever
        wrote others into the file was not shown the credential.

        Raises:
            ValueError: The check has none of one, or the entry asks elsewhere. What is
                missing is named, never quoted.
        """
        missing = self._still_out()
        if self._asks_elsewhere(stored) and (
            unsaid := [*missing, *self._kept_unsaid(stored)]
        ):
            raise ValueError(
                f"{unsaid[0]} is kept only for the address and the agents the check has "
                "now, and this entry changes its target, connect_to, verify_ssl or "
                "agents: write the value into the entry, or null to clear it"
            )
        if not missing:
            return self
        kept: dict[str, Any] = {"left_out": None}
        had = {name.lower(): value for name, value in (stored.headers or {}).items()}
        for what in missing:
            name = what.removeprefix("headers.")
            if what == "body" and stored.body:
                kept["body"] = stored.body
            elif what != "body" and name.lower() in had:
                kept.setdefault("headers", dict(self.headers or {}))
                kept["headers"][name] = had[name.lower()]
            else:
                raise ValueError(f"{what} {_WAS_LEFT_OUT}")
        return self.model_copy(update=kept)

    def as_create(self) -> CheckCreate:
        """The new check the entry asks for.

        Raises:
            ValueError: What its export left out is not given (`ValidationError`: a
                setting is outside what a check takes).
        """
        if missing := self._still_out():
            raise ValueError(f"{', '.join(missing)} {_WAS_LEFT_OUT}")
        return CheckCreate.model_validate(
            {"display_name": self.name, **self.settings()}
        )


class CheckExportEntry(BaseModel):
    """A check as an export carries it: whatever is stored, held to no limit, so
    one value stored before a limit existed never stops an agent's export. The
    import holds it to `CheckExport`, and refuses such an entry by name."""

    name: str
    check_type: AgentCheckType
    target: str
    interval: int = Field(description="Interval in seconds")
    uses_agent_interval: bool = Field(
        description="The check runs at its agent's interval; `interval` is then not "
        "the check's own",
    )
    timeout: int = Field(description="Timeout in seconds")
    retry_attempts: int = Field(description="Number of retry attempts")
    enabled: bool = Field(description="Whether check is enabled")
    description: StoredDescription | None
    http_method: HttpMethod | None
    expected_status: int | None
    accepted_statuses: list[str] | None
    assertions: StoredAssertions
    keep_failed_answer: KeepFailedAnswer
    headers: dict[str, str] | None
    body: str | None
    connect_to: str | None
    left_out: LeftOut
    tls: TcpTls
    json_path: str | None
    expected_value: str | None
    tags: StoredTags | None
    retry_interval_seconds: int | None = Field(description="Seconds between retries")
    resend_notification_after: int | None = Field(
        description="Failures before a notification is sent again"
    )
    latency_warn_ms: int | None = Field(
        description="Milliseconds past which the check, though up, is degraded"
    )
    latency_fail_ms: int | None = Field(
        description="Milliseconds past which a run is reported as failed"
    )
    verify_ssl: bool | None = Field(description="Verify SSL certificates (http, json)")
    record_type: DnsRecordType | None
    nameserver: str | None = Field(description="DNS nameserver")
    port: int | None = Field(description=PORT_DESCRIPTION)
    expect_value: str | None = Field(description="Expected DNS answer")
    connection_string: str | None = Field(
        description="Database connection string (mysql, postgres)"
    )
    query: str | None = Field(description="SQL query (mysql, postgres)")
    script_code: str | None = Field(description="Synthetic script")
    script_ref: str | None = Field(description="Shared script it runs, by name")
    script_params: dict[str, Any] | None = Field(description="What its script is given")
    script_secrets: list[str] | None = Field(
        description="Stored secrets its script is given, by name"
    )
    assignment_mode: AssignmentMode | None = Field(
        description="Where the check runs: manual (on the agent imported onto), "
        "replicate or distribute (on the agents its selector reaches)",
    )
    agent_selector: StoredSelector = Field(
        description="The agents a replicate or distribute check reaches"
    )
    depends_on: str | None = Field(
        description="Name of the check, on the agent imported onto, this one depends on",
    )
    depends_on_check_id: UUID | None = Field(
        description="Id of another agent's check this one depends on"
    )


class CheckExportDocument(BaseModel):
    """An agent's checks, exported: the document an import takes back."""

    agent_id: UUID
    agent_name: str | None
    agent_hostname: str | None
    total_checks: int
    checks: list[CheckExportEntry]
