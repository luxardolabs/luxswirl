"""
Pydantic schemas for Check domain.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BeforeValidator,
    Field,
    ValidatorFunctionWrapHandler,
    WithJsonSchema,
    WrapValidator,
    model_validator,
)

from app.core.check_placement import stored_selector, writable_selector
from app.core.latency_limits import MAX_LATENCY_LIMIT_MS
from app.models.enum_model import (
    AssignmentMode,
    BulkCheckOutcome,
    CheckHealthStatus,
    CheckType,
    DnsRecordType,
    HttpMethod,
)
from app.schemas.agent_schema import AgentOption
from app.schemas.base_schema import (
    MAX_TAG_LENGTH,
    MAX_TAGS,
    BaseSchema,
    CheckTagList,
    DisplayName,
    EncryptedText,
    StorableJson,
    StorableText,
    TimestampSchema,
    finite_json,
    upper_or_none,
)
from app.schemas.check_assertion_schema import AssertionsField, StoredAssertions
from app.schemas.check_type_schema import AgentCheckType
from app.shared.accepted_status import AcceptedStatuses
from app.shared.check_assertion import require_assertions_of
from app.shared.request_settings import (
    MAX_BODY,
    MAX_HEADER_VALUE,
    MAX_HEADERS,
    require_request_of,
)
from app.shared.script_params import MAX_PARAMS_CHARS, MAX_SCRIPT_SECRETS
from app.shared.secret_reference import NAME_PATTERN

# What `resend_notification_after` asks for, wherever it is set.
RESEND_AFTER_MEANING = (
    "Send a down notification again after this many failures in a row since the "
    "last one, beside the alert's own resend interval and within its max resends. "
    "Null: by the alert's interval alone"
)

# Accept the case a client sent (`get`, `aaaa`) and an empty form value.
HttpMethodField = Annotated[HttpMethod | None, BeforeValidator(upper_or_none)]
DnsRecordTypeField = Annotated[DnsRecordType | None, BeforeValidator(upper_or_none)]


def _accepted_statuses(value: object) -> object:
    """A list of statuses as it is stored; null is none."""
    return None if value is None else list(AcceptedStatuses.parse(value).entries)


AcceptedStatusesField = Annotated[
    Annotated[list[StorableText], Field(max_length=20)] | None,
    BeforeValidator(_accepted_statuses),
    Field(
        description="Every HTTP status an http or json check passes on: codes "
        '(`"200"`, `"401"`) and classes (`"2xx"`). In place of `expected_status`',
    ),
]


LatencyWarnMs = Annotated[
    Annotated[int, Field(ge=1, le=MAX_LATENCY_LIMIT_MS)] | None,
    Field(
        description="Milliseconds past which the check, though up, is degraded. Judged by "
        "the slowest of the latest results of the agents that run it"
    ),
]
LatencyFailMs = Annotated[
    Annotated[int, Field(ge=1, le=MAX_LATENCY_LIMIT_MS)] | None,
    Field(description="Milliseconds past which a run is reported as failed"),
]


KeepFailedAnswer = Annotated[
    bool | None,
    Field(
        description="Keep the first 4 KB of the answer when an http or json check fails, "
        "for editors and admins to read (`response_data` of a result). Off unless set: "
        "an answer can hold personal data or a credential, and is stored unencrypted "
        "for as long as raw results are"
    ),
]


HeadersField = Annotated[
    dict[
        Annotated[StorableText, Field(max_length=256)],
        Annotated[StorableText, Field(max_length=MAX_HEADER_VALUE)],
    ]
    | None,
    Field(
        max_length=MAX_HEADERS,
        description="Headers an http or json check sends, by name. A value is kept from "
        "viewers, and may refer to a stored secret: `Bearer {{secret:name}}`. They are "
        "never sent on to another host by a redirect",
    ),
]


def _as_sent(value: Any, judged: ValidatorFunctionWrapHandler) -> Any:
    """A body with the spaces and line breaks at its ends, which the schemas take off
    every text: they can be part of what it says. A blank one is none, as elsewhere."""
    read = judged(value)
    return value if read and isinstance(value, str) else read


BodyField = Annotated[
    StorableText | None,
    Field(
        max_length=MAX_BODY,
        description="The body an http or json check sends, with a method that has one "
        "(POST, PUT, PATCH, DELETE). It is kept from viewers, and may refer to a stored "
        "secret: in a JSON or form body the value is escaped as that needs",
    ),
    WrapValidator(_as_sent),
]
ConnectToField = Annotated[
    StorableText | None,
    Field(
        max_length=300,
        description="An address and port an http or json check connects to in place of "
        "its target's name (`10.0.0.5:443`), as `curl --resolve` does: TLS and the Host "
        "header keep the name, and the certificate read is that address's",
    ),
]


def _bounded_params(value: dict[str, Any]) -> dict[str, Any]:
    if len(json.dumps(value)) > MAX_PARAMS_CHARS:
        raise ValueError(f"script_params is at most {MAX_PARAMS_CHARS:,} characters")
    return value


ScriptRefField = Annotated[
    StorableText | None,
    Field(
        pattern=rf"^{NAME_PATTERN}$",
        description="The shared script a synthetic check runs, by name, in place of "
        "`script_code`",
    ),
]
ScriptParamsField = Annotated[
    Annotated[
        StorableJson, AfterValidator(finite_json), AfterValidator(_bounded_params)
    ]
    | None,
    Field(
        description="What a synthetic check's script is given as `params`: "
        '`async def run_check(page, target, params)` reads `params["path"]`. Not for '
        "credentials, which are `script_secrets`"
    ),
]
ScriptSecretsField = Annotated[
    list[Annotated[StorableText, Field(pattern=rf"^{NAME_PATTERN}$")]] | None,
    Field(
        max_length=MAX_SCRIPT_SECRETS,
        description="The stored secrets a synthetic check's script is given, by name: it "
        'reads `params.secrets["name"]`. Such a run keeps no screenshot and no trace',
    ),
]


# The agents a replicate or distribute check runs on, as a write sets it. A stored one
# is read as it is (`CheckInDB`): the matcher reads any shape.
AgentSelector = Annotated[StorableJson, AfterValidator(writable_selector)]
# One that is no object at all names nothing, and is served as none.
StoredSelector = Annotated[dict[str, Any] | None, BeforeValidator(stored_selector)]


class OneStatusRule(BaseSchema):
    """A check is judged by one status or by a list of them, never both."""

    @model_validator(mode="after")
    def _one_status_rule(self) -> Self:
        if (
            getattr(self, "expected_status", None) is not None
            and getattr(self, "accepted_statuses", None) is not None
        ):
            raise ValueError("Send expected_status or accepted_statuses, not both")
        return self


# Seconds between a check's retries when none is given.
DEFAULT_RETRY_INTERVAL_SECONDS = 30

# What `port` means by check type (`app.core.check_port`).
PORT_DESCRIPTION = (
    "A dns check's nameserver port, or a tcp check's port, which is stored in its "
    "target (host:port, an IPv6 address as [addr]:port). Refused for any other type"
)


# A stored check's text as it is read: any value, since a row stored before a limit
# existed must still be served. API v1 documents the limits a check is written with, and
# they stay documented: what every write since then stores holds to them.
StoredName = Annotated[
    str, WithJsonSchema({"type": "string", "minLength": 1, "maxLength": 255})
]
StoredTarget = Annotated[
    str, WithJsonSchema({"type": "string", "minLength": 1, "maxLength": 512})
]
StoredDescription = Annotated[
    str, WithJsonSchema({"type": "string", "maxLength": 1000})
]
StoredTags = Annotated[
    list[str],
    WithJsonSchema(
        {
            "type": "array",
            "maxItems": MAX_TAGS,
            "items": {"type": "string", "maxLength": MAX_TAG_LENGTH},
        }
    ),
]


TcpTls = Annotated[
    bool | None,
    Field(
        description="A tcp check: finish a TLS handshake once connected, and report the "
        "certificate, as an https check does. The certificate is not verified: a "
        "self-signed one passes, and so does an expired one, which the SSL "
        "certificate alert tells of. Off unless set"
    ),
]


class CheckBase(BaseSchema):
    """What every check has. It reads stored rows too, so it holds no limit: one
    belongs to the input (`CheckCreate`), or a row stored before it could not be read."""

    display_name: StoredName = Field(..., description="Display name of the check")
    # CheckType IS the validation — bad value is a 422, no hand-maintained list.
    check_type: CheckType = Field(..., description="Type of check")
    target: StoredTarget = Field(..., description="Check target")
    description: StoredDescription | None = Field(None, description="Check description")


class OneScript(BaseSchema):
    """A synthetic check runs a script of its own or a shared one, never both."""

    @model_validator(mode="after")
    def _one_script(self) -> Self:
        if getattr(self, "script_code", None) and getattr(self, "script_ref", None):
            raise ValueError("Send script_code or script_ref, not both")
        return self


class CheckCreate(CheckBase, OneStatusRule, OneScript):
    """Schema for creating a new check."""

    display_name: DisplayName = Field(
        ..., min_length=1, max_length=255, description="Display name of the check"
    )
    check_type: AgentCheckType = Field(..., description="Type of check")
    # What is written must fit the encrypted column; a stored row is read as it is.
    target: EncryptedText = Field(
        ..., min_length=1, max_length=512, description="Check target"
    )
    description: StorableText | None = Field(
        None, max_length=1000, description="Check description"
    )

    interval_seconds: int | None = Field(
        None, gt=0, le=86400, description="Check interval in seconds"
    )
    timeout_seconds: int = Field(
        10, gt=0, le=300, description="Check timeout in seconds"
    )
    enabled: bool = Field(True, description="Whether check is enabled")

    # Retry configuration
    retry_attempts: int | None = Field(
        None,
        ge=0,
        le=10,
        description="Retries after a failed attempt; left out, the setting "
        "check.default_retry_attempts",
    )
    retry_interval_seconds: int = Field(
        DEFAULT_RETRY_INTERVAL_SECONDS,
        ge=1,
        le=300,
        description="Retry interval in seconds (Heartbeat Retry Interval)",
    )
    resend_notification_after: int | None = Field(
        None,
        ge=1,
        le=100,
        description=RESEND_AFTER_MEANING,
    )
    latency_warn_ms: LatencyWarnMs = None
    latency_fail_ms: LatencyFailMs = None
    tags: CheckTagList | None = Field(
        None, description="Tags for organizing/filtering checks"
    )

    # Agent assignment (Phase 2)
    assignment_mode: AssignmentMode = Field(
        AssignmentMode.MANUAL,
        description="Assignment mode: manual, replicate, distribute",
    )
    agent_selector: AgentSelector | None = Field(
        None, description="Agent selector for replicate/distribute modes"
    )

    # Synthetic check script
    script_code: StorableText | None = Field(
        None, description="Python script code for synthetic checks (Playwright async)"
    )
    script_ref: ScriptRefField = None
    script_params: ScriptParamsField = None
    script_secrets: ScriptSecretsField = None

    # Check-type-specific configuration (JSONB - accepts any fields)
    # These fields come from UI forms and get packed into check_config
    http_method: HttpMethodField = Field(None, description="HTTP method")
    verify_ssl: bool | None = Field(None, description="Verify SSL certificates")
    expected_status: int | None = Field(
        None, ge=100, le=599, description="Expected HTTP status"
    )
    accepted_statuses: AcceptedStatusesField = None
    assertions: AssertionsField = None
    keep_failed_answer: KeepFailedAnswer = None
    headers: HeadersField = None
    body: BodyField = None
    connect_to: ConnectToField = None
    tls: TcpTls = None
    json_path: StorableText | None = Field(
        None, max_length=500, description="JSON path"
    )
    expected_value: StorableText | None = Field(
        None, max_length=500, description="Expected value"
    )
    record_type: DnsRecordTypeField = Field(None, description="DNS record type")
    nameserver: StorableText | None = Field(
        None, max_length=255, description="DNS nameserver"
    )
    port: int | None = Field(None, ge=1, le=65535, description=PORT_DESCRIPTION)
    expect_value: StorableText | None = Field(
        None, max_length=500, description="Expected DNS value"
    )
    connection_string: StorableText | None = Field(
        None, max_length=1000, description="Database connection string"
    )
    query: StorableText | None = Field(None, max_length=5000, description="SQL query")

    depends_on_check_id: UUID | None = Field(
        None,
        description="Parent check this one depends on; its notifications are held while the parent, or a check above it, is down",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "display_name": "api_health",
                "check_type": "http",
                "target": "https://api.example.com/health",
                "description": "Check API health endpoint",
                "interval_seconds": 60,
                "timeout_seconds": 10,
                "expected_status": 200,
                "enabled": True,
                "http_method": "GET",
                "tags": ["production", "api"],
            }
        }
    }

    @model_validator(mode="after")
    def _assertions_judged(self) -> Self:
        require_assertions_of(self.check_type, self.assertions, self.http_method)
        require_request_of(
            self.check_type,
            headers=self.headers,
            body=self.body,
            connect_to=self.connect_to,
            method=self.http_method,
        )
        return self


class CheckUpdate(OneStatusRule, OneScript):
    """Schema for updating a check."""

    display_name: DisplayName | None = Field(None, min_length=1, max_length=255)
    check_type: AgentCheckType | None = None
    # The create limits: past them the column refuses the value as a database
    # error (the target is stored encrypted, which makes it longer).
    target: EncryptedText | None = Field(None, min_length=1, max_length=512)
    description: StorableText | None = Field(None, max_length=1000)
    interval_seconds: int | None = Field(None, gt=0, le=86400)
    timeout_seconds: int | None = Field(None, gt=0, le=300)
    enabled: bool | None = None
    retry_attempts: int | None = Field(None, ge=0, le=10)
    retry_interval_seconds: int | None = Field(None, ge=1, le=300)
    resend_notification_after: int | None = Field(
        None, ge=1, le=100, description=RESEND_AFTER_MEANING
    )
    latency_warn_ms: LatencyWarnMs = None
    latency_fail_ms: LatencyFailMs = None
    tags: CheckTagList | None = None

    # Agent assignment (Phase 2)
    assignment_mode: AssignmentMode | None = None
    agent_selector: AgentSelector | None = None

    # Synthetic check script
    script_code: StorableText | None = None
    script_ref: ScriptRefField = None
    script_params: ScriptParamsField = None
    script_secrets: ScriptSecretsField = None

    # Check-type-specific configuration (JSONB - accepts any fields)
    http_method: HttpMethodField = None
    verify_ssl: bool | None = None
    expected_status: int | None = Field(None, ge=100, le=599)
    accepted_statuses: AcceptedStatusesField = None
    assertions: AssertionsField = None
    keep_failed_answer: KeepFailedAnswer = None
    headers: HeadersField = None
    body: BodyField = None
    connect_to: ConnectToField = None
    tls: TcpTls = None
    json_path: StorableText | None = Field(None, max_length=500)
    expected_value: StorableText | None = Field(None, max_length=500)
    record_type: DnsRecordTypeField = None
    nameserver: StorableText | None = Field(None, max_length=255)
    port: int | None = Field(None, ge=1, le=65535, description=PORT_DESCRIPTION)
    expect_value: StorableText | None = Field(None, max_length=500)
    connection_string: StorableText | None = Field(None, max_length=1000)
    query: StorableText | None = Field(None, max_length=5000)
    depends_on_check_id: UUID | None = Field(
        None,
        description="Parent check this one depends on; its notifications are held while the parent, or a check above it, is down",
    )


class CheckInDB(CheckBase, TimestampSchema):
    """Schema for check in database."""

    id: UUID = Field(..., description="Check UUID")
    agent_id: UUID = Field(..., description="Foreign key to agent (UUID)")
    interval_seconds: int | None = None
    timeout_seconds: int | None = None
    expected_status: int | None = None
    accepted_statuses: list[str] | None = None
    assertions: StoredAssertions = None
    keep_failed_answer: KeepFailedAnswer = None
    headers: dict[str, str] | None = None
    body: Annotated[str | None, WrapValidator(_as_sent)] = None
    connect_to: str | None = None
    tls: TcpTls = None
    enabled: bool = True
    # HTTP/JSON check fields
    http_method: HttpMethodField = None
    verify_ssl: bool | None = None
    json_path: str | None = None
    expected_value: str | None = None
    # DNS check fields
    record_type: DnsRecordTypeField = None
    nameserver: str | None = None
    port: int | None = None
    expect_value: str | None = None
    # MySQL/Postgres check fields
    connection_string: str | None = None
    query: str | None = None
    # Common fields
    retry_attempts: int | None = None
    retry_interval_seconds: int | None = None
    resend_notification_after: int | None = None
    latency_warn_ms: int | None = None
    latency_fail_ms: int | None = None
    tags: list[str] | None = None
    script_code: str | None = None
    script_ref: str | None = None
    script_params: dict[str, Any] | None = None
    script_secrets: list[str] | None = None
    depends_on_check_id: UUID | None = None
    # Assignment: how the check reaches agents beyond its own
    assignment_mode: AssignmentMode = AssignmentMode.MANUAL
    agent_selector: StoredSelector = None


class CheckStatusInfo(BaseSchema):
    """What a status-dashboard row reads about a check (no config, no secrets)."""

    id: UUID
    display_name: str
    check_type: CheckType
    # Whether the check is or has ever been synthetic: a viewer reads its results
    # as a synthetic run's whatever its type is now.
    ran_synthetic: bool
    target: str
    enabled: bool
    tags: list[str] | None = None
    depends_on_check_id: UUID | None = None
    interval_seconds: int | None = None
    latency_warn_ms: int | None = None


class AgentCheckCounts(BaseSchema):
    """How many checks an agent has, and how many of them are enabled."""

    total: int = 0
    enabled: int = 0


class CheckView(CheckInDB):
    """A check as the web panels read it: every stored field, plus its agent.

    Validates straight from a loaded Check row (`Check.agent` loads with it).
    """

    agent: AgentOption | None = None
    fully_qualified_name: str


class CheckResponse(CheckInDB):
    """Schema for check API responses: a check an agent runs."""

    check_type: AgentCheckType = Field(..., description="Type of check")

    fully_qualified_name: str = Field(
        ..., description="Fully qualified check name (agent:check)"
    )
    latest_status: CheckHealthStatus | None = Field(
        None, description="Latest check status"
    )
    latest_latency_ms: float | None = Field(
        None, description="Latest latency in milliseconds"
    )
    success_rate_24h: float | None = Field(
        None, description="24-hour success rate percentage"
    )
    degraded: bool | None = Field(
        None,
        description="Whether the check, though up, is slower than its latency_warn_ms",
    )
    slowest_latency_ms: float | None = Field(
        None,
        description="The latency that degrades it, the slowest of the agents that run "
        "it; null while it is not degraded",
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "id": "550e8400-e29b-41d4-a716-446655440000",
                "agent_id": "550e8400-e29b-41d4-a716-446655440001",
                "display_name": "api_health",
                "check_type": "http",
                "target": "https://api.example.com/health",
                "description": "Check API health endpoint",
                "interval_seconds": 60,
                "timeout_seconds": 10,
                "expected_status": 200,
                "enabled": True,
                "created_at": "2024-01-01T00:00:00Z",
                "updated_at": "2024-01-01T12:00:00Z",
                "fully_qualified_name": "prod-web-01:api_health",
                "latest_status": "up",
                "latest_latency_ms": 45.2,
                "success_rate_24h": 99.5,
            }
        }
    }


class CheckListResponse(BaseSchema):
    """Schema for listing checks."""

    checks: list[CheckResponse] = Field(..., description="List of checks")
    total: int = Field(..., description="Total number of checks")
    enabled_count: int = Field(..., description="Number of enabled checks")
    disabled_count: int = Field(..., description="Number of disabled checks")
    block_private_networks: bool = Field(
        False,
        description=(
            "Whether the agent refuses private-network addresses when it connects "
            "(Settings > Security). It always refuses cloud-metadata addresses"
        ),
    )


class AgentSecret(BaseSchema):
    """A stored secret as the agent that runs a check is given it: its value and where
    that may go, or why it is withheld."""

    name: str = Field(..., description="The name the check refers to it by")
    value: str | None = Field(
        None, description="The value; null when it is withheld", repr=False
    )
    origins: list[str] = Field(
        default_factory=list,
        description="Each scheme, host and port the value may be sent to",
    )
    allow_unverified_tls: bool = Field(
        False, description="Whether it may go where TLS does not prove who answers"
    )
    refused: str | None = Field(
        None, description="Why the value is withheld, which the check reports"
    )


class AgentCheck(CheckResponse):
    """A check as the agent that runs it reads it. The one answer that holds a stored
    secret's value: no other is made from this."""

    secrets: list[AgentSecret] = Field(
        default_factory=list, description="The stored secrets the check refers to"
    )


class AgentCheckList(BaseSchema):
    """The checks one agent runs, as it reads them."""

    checks: list[AgentCheck] = Field(..., description="List of checks")
    total: int = Field(..., description="Total number of checks")
    enabled_count: int = Field(..., description="Number of enabled checks")
    disabled_count: int = Field(..., description="Number of disabled checks")
    block_private_networks: bool = Field(
        False,
        description=(
            "Whether the agent refuses private-network addresses when it connects "
            "(Settings > Security). It always refuses cloud-metadata addresses"
        ),
    )
    config_version: str | None = Field(
        None,
        description=(
            "The version of this list, as the agent's heartbeats are answered it: one "
            "answered another version has the agent fetch its checks again"
        ),
    )


class BulkCheckCreateRequest(OneStatusRule):
    """Schema for bulk check creation request (single item)."""

    url: EncryptedText = Field(
        ..., min_length=1, max_length=512, description="URL or target to check"
    )
    display_name: DisplayName | None = Field(
        None,
        max_length=255,
        description="Display name (auto-generated if not provided)",
    )
    interval_seconds: int | None = Field(
        None, gt=0, le=86400, description="Check interval in seconds"
    )
    timeout_seconds: int | None = Field(
        10, gt=0, le=300, description="Check timeout in seconds"
    )
    enabled: bool = Field(True, description="Whether check is enabled")
    tags: CheckTagList | None = Field(
        None, description="Tags for organizing/filtering checks"
    )
    resend_notification_after: int | None = Field(
        None,
        ge=1,
        le=100,
        description=RESEND_AFTER_MEANING,
    )
    retry_attempts: int | None = Field(
        None,
        ge=0,
        le=10,
        description="Retries after a failed attempt; left out, the setting "
        "check.default_retry_attempts",
    )
    retry_interval_seconds: int | None = Field(
        None, ge=1, le=300, description="Seconds between retries (unset: the default)"
    )
    latency_warn_ms: LatencyWarnMs = None
    latency_fail_ms: LatencyFailMs = None
    expected_status: int | None = Field(
        None, ge=100, le=599, description="Expected HTTP status code"
    )
    accepted_statuses: AcceptedStatusesField = None
    assertions: AssertionsField = None
    keep_failed_answer: KeepFailedAnswer = None
    http_method: HttpMethodField = Field(
        None, description="HTTP method (GET, POST, etc.)"
    )
    verify_ssl: bool | None = Field(
        True, description="Verify SSL certificates for HTTPS"
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "url": "https://api.example.com/health",
                "display_name": "api-health",
                "interval_seconds": 60,
                "enabled": True,
                "tags": ["production", "api"],
            }
        }
    }


class BulkCheckResult(BaseSchema):
    """Schema for individual bulk check result."""

    url: str = Field(..., description="The input URL")
    status: BulkCheckOutcome = Field(..., description="Result status")
    check_id: UUID | None = Field(None, description="Check UUID if successful")
    display_name: str | None = Field(None, description="Name assigned to the check")
    check_type: CheckType | None = Field(
        None, description="Detected check type (http or tcp)"
    )
    error: str | None = Field(None, description="Error message if failed")

    model_config = {
        "json_schema_extra": {
            "example": {
                "url": "https://api.example.com/health",
                "status": "success",
                "check_id": "550e8400-e29b-41d4-a716-446655440000",
                "display_name": "api-health",
                "check_type": "https",
                "error": None,
            }
        }
    }


class BulkCheckCreateResponse(BaseSchema):
    """Schema for bulk check creation response."""

    total: int = Field(..., description="Total number of checks requested")
    succeeded: int = Field(..., description="Number of successfully created checks")
    failed: int = Field(..., description="Number of failed checks")
    results: list[BulkCheckResult] = Field(
        ..., description="Detailed results for each check"
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "total": 3,
                "succeeded": 2,
                "failed": 1,
                "results": [
                    {
                        "url": "https://api.example.com/health",
                        "status": "success",
                        "check_id": "550e8400-e29b-41d4-a716-446655440000",
                        "display_name": "api-health",
                        "check_type": "https",
                        "error": None,
                    },
                    {
                        "url": "invalid-url",
                        "status": "failed",
                        "check_id": None,
                        "display_name": None,
                        "check_type": None,
                        "error": "Invalid URL format",
                    },
                ],
            }
        }
    }


type SearchText = dict[UUID, tuple[str, str]]
"""What a search of checks matches, by check id: the name, and the target as the
reader is shown it, both case-folded."""


@dataclass(frozen=True)
class DashboardCheckAgent:
    """The agent as a dashboard row names it.

    Flat values, not the ORM relationship: reading `check.agent.tags` off a
    detached Check lazy-loads outside the session and raises MissingGreenlet.
    """

    id: UUID
    agent_name: str | None
    tags: list[str]


@dataclass(frozen=True)
class DashboardCheck:
    """One check on a dashboard or public status page, status included.

    Field names match what the templates already read, because this replaces
    ORM Check objects that had `latest_status`, `latest_success` and
    `latency_ms` setattr'd onto them — display data written onto a database
    row. The status was always available on the StatusRow beside it, so this is
    projected from that and the checks are no longer re-fetched at all.
    """

    id: UUID
    display_name: str
    check_type: CheckType
    target: str
    tags: list[str]
    enabled: bool
    agent: DashboardCheckAgent
    # Status, computed from results rather than columns on the check.
    latest_status: CheckHealthStatus
    latest_success: bool | None
    latency_ms: float | None
    # The latency that degrades a check that is up, else None (app.core.latency_limits).
    slow_ms: float | None
    latency_warn_ms: int | None
    # Each uptime is None when the check has no results in that window.
    uptime_24h: float | None

    # Filled in by a later pass over the same rows (the bulk uptime/bars
    # queries), via dataclasses.replace rather than mutation — the whole point
    # of the frozen dataclass is that a display value cannot be written onto
    # something that looks like a database row.
    uptime_7d: float | None = None
    uptime_30d: float | None = None
    uptime_90d: float | None = None
    # A heartbeat that is up, whose call is due and still within its grace.
    late: bool = False
    last_failure_at: datetime | None = None
    minute_bars: list[dict[str, Any]] = field(default_factory=list)
    sparkline_path: str = ""

    @property
    def degraded(self) -> bool:
        """Whether it is up and drawn as degraded: over its own limit, or late."""
        return self.slow_ms is not None or self.late

    @property
    def shown_status(self) -> str:
        """The word its status pip says: its health, or that it is up and degraded."""
        return "degraded" if self.degraded else self.latest_status


@dataclass(frozen=True)
class DashboardUrls:
    """Finished hrefs for the status dashboard's own actions (fw.urls_from_route_names)."""

    page: str
    create_form: str
    heartbeat_form: str
    heartbeat_groups: str
    summary: str
    bulk_action: str
    bulk_delete_impact: str
    bulk_modify: str


@dataclass(frozen=True)
class CheckCreateUrls:
    """Finished hrefs for the new-check form panel (fw.urls_from_route_names)."""

    create: str
    assignment_mode_selector: str
    retry_room: str
    bulk_preview: str
    test: str


@dataclass(frozen=True)
class CheckFormUrls:
    """Finished hrefs for the check form / dependents panels.

    A dataclass, not a dict: Jinja resolves `x.update` to dict.update — the bound
    METHOD — before it ever tries the key, so a dict silently renders
    "<built-in method update of dict object …>" into the form's hx-post.
    """

    clone: str
    update: str
    test: str
    dependents: str
    update_dependents: str


@dataclass
class BulkCheckCreateSummary:
    """How many checks a bulk-create made, how many it passed over, and how many
    were refused, the first few named with the reason.

    Distinct from BulkCheckResult above, which is ONE row of a bulk create —
    a single URL and what became of it. This is the tally for the whole run.
    """

    created_count: int
    skipped_count: int
    refused_count: int = 0
    errors: list[str] = field(default_factory=list[str])
    # The names of the checks made.
    made: list[str] = field(default_factory=list[str])
