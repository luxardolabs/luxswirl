"""
Centralized string enums for LuxSwirl models.

Every value that's stored as a `String` column representing a finite set of
states or types is declared here as a `StrEnum`-compatible class. Database
columns remain `String(N)` for migration flexibility — the canonical mapping
between domain concepts and stored strings lives in this file.

Why centralize:
- Single source of truth for valid values per concept
- Renaming a value changes one line; mypy and grep find every consumer
- Pydantic schemas can use these directly for request/response validation
- Templates can iterate `MyEnum.__members__` to render dropdowns without drift

Convention:
- Class names are PascalCase, suffixed with their concept (Status, Type, Role)
- Members are SCREAMING_SNAKE_CASE
- String values are lowercase snake_case (matches DB storage)
- Each class inherits `StrEnum` for transparent string compatibility —
  `MyStatus.FOO == "foo"` is True, `str(MyStatus.FOO) == "foo"`, and JSON
  serializes as the string value.
"""

from enum import Enum, StrEnum
from typing import Any, Literal

# ============================================================================
# Notifications
# ============================================================================


class NotificationStatus(StrEnum):
    """Where a decided notification stands: awaiting delivery (pending,
    sending, retrying) or its outcome (the rest)."""

    # Decided, waiting for the delivery worker.
    PENDING = "pending"
    # Claimed by a delivery worker, its lease running.
    SENDING = "sending"
    # An attempt failed; tried again at `next_attempt_at`.
    RETRYING = "retrying"
    SENT = "sent"
    FAILED = "failed"
    RATE_LIMITED = "rate_limited"
    DEDUPLICATED = "deduplicated"
    SUPPRESSED = "suppressed"


class NotificationProviderType(StrEnum):
    """Built-in notification delivery channels."""

    EMAIL = "email"
    WEBHOOK = "webhook"
    HOMEASSISTANT = "homeassistant"


# ============================================================================
# Checks
# ============================================================================


class CheckType(StrEnum):
    """What a check watches. An agent runs every type but `heartbeat`, whose job
    calls the server."""

    PING = "ping"
    HTTP = "http"
    TCP = "tcp"
    JSON = "json"
    DNS = "dns"
    MYSQL = "mysql"
    POSTGRES = "postgres"
    SYNTHETIC = "synthetic"
    HEARTBEAT = "heartbeat"


# The check types whose target a database driver reads.
DATABASE_CHECK_TYPES = frozenset({CheckType.MYSQL, CheckType.POSTGRES})
# The check types judged by the HTTP answer they get.
ANSWER_CHECK_TYPES = frozenset({CheckType.HTTP, CheckType.JSON})
# Those with a setting that not every agent can judge by (`core/agent_features.py`).
FEATURED_CHECK_TYPES = (
    ANSWER_CHECK_TYPES | DATABASE_CHECK_TYPES | {CheckType.TCP, CheckType.SYNTHETIC}
)


class ShownStatus(StrEnum):
    """The status a person reads in a notification. Not stored on its own: read from
    what the notification says (`NotificationContext.status_label`)."""

    UP = "UP"
    DOWN = "DOWN"
    NO_DATA = "NO DATA"
    OFFLINE = "OFFLINE"


class AlertNews(StrEnum):
    """What an alert's notification tells of, in the word a person reads. Kept in
    the notification's payload (`NotificationContext.news`), where a value this
    release does not know reads as none.

    ``latency`` is a latency that meets a limit it is not over (`<`, `<=`, `==`).
    """

    DOWN = "DOWN"
    UP = "UP"
    SLOW = "SLOW"
    LATENCY = "LATENCY"
    LATENCY_OK = "LATENCY OK"
    CERTIFICATE = "CERTIFICATE"
    CERTIFICATE_OK = "CERTIFICATE OK"
    NO_DATA = "NO DATA"
    REPORTING = "REPORTING"
    OFFLINE = "OFFLINE"
    ONLINE = "ONLINE"
    # Of LuxSwirl itself, not of what it watches.
    PROBLEM = "PROBLEM"
    PROBLEM_OVER = "PROBLEM OVER"
    NEW_HEARTBEAT = "NEW HEARTBEAT"

    @classmethod
    def known(cls, value: object) -> AlertNews | None:
        """The news `value` names, or None when it names none this release has."""
        return next((news for news in cls if news == value), None)


class OutageState(StrEnum):
    """How a past outage stands now. Not stored: read from a check's results.

    ``over`` (a success ended it), ``ongoing`` (the check is down now), ``unknown``
    (its last result failed, and nothing has reported since).
    """

    OVER = "over"
    ONGOING = "ongoing"
    UNKNOWN = "unknown"


class UptimeGroupBy(StrEnum):
    """What the checks of one line of the report share."""

    TAG = "tag"
    STATUS_PAGE = "status_page"
    CHECK = "check"


class CheckHealthStatus(StrEnum):
    """Derived health of a check, used by the status dashboard filter.

    Not stored — computed from a check's latest result(s): ``up`` (last result
    succeeded), ``down`` (last result failed), ``unknown`` (no recent result).
    This is the closed set the status-page status filter accepts.
    """

    UP = "up"
    DOWN = "down"
    UNKNOWN = "unknown"


class CheckFailureKind(StrEnum):
    """The kind of a failed check result, as the agent names it. The agent's own
    copy is `app.shared.check_error.CheckFailureKind`, held to this one by
    `tests/check_results/test_viewer_reads_error_kind.py`."""

    TIMEOUT_ERROR = "timeout_error"
    CONNECTION_ERROR = "connection_error"
    CONNECTION_REFUSED = "connection_refused"
    NAME_UNRESOLVED = "name_unresolved"
    TLS_ERROR = "tls_error"
    BLOCKED = "blocked"
    INVALID_CONFIG = "invalid_config"
    HTTP_STATUS = "http_status"
    SLOW_RESPONSE = "slow_response"
    LATENCY_LIMIT = "latency_limit"
    CONTENT_MISMATCH = "content_mismatch"
    INVALID_RESPONSE = "invalid_response"
    HOST_UNREACHABLE = "host_unreachable"
    DNS_NXDOMAIN = "dns_nxdomain"
    DNS_NO_ANSWER = "dns_no_answer"
    DNS_NO_NAMESERVERS = "dns_no_nameservers"
    DNS_ERROR = "dns_error"
    DATABASE_ERROR = "database_error"
    QUERY_ERROR = "query_error"
    AUTHENTICATION_ERROR = "authentication_error"
    AGENT_NO_PROCESS = "agent_no_process"
    UNKNOWN_ERROR = "unknown_error"


class CheckErrorType(StrEnum):
    """The broad category of a failed check result, the six values every release
    takes: the agent sends each `CheckFailureKind`'s category beside it."""

    TIMEOUT_ERROR = "timeout_error"
    CONNECTION_ERROR = "connection_error"
    DATABASE_ERROR = "database_error"
    QUERY_ERROR = "query_error"
    AUTHENTICATION_ERROR = "authentication_error"
    UNKNOWN_ERROR = "unknown_error"


class HttpMethod(StrEnum):
    """Request method an HTTP or JSON check sends: the RFC 9110 methods and
    PATCH, every one the agent can send (it passes the method through).

    Uppercase, unlike the other enums here: the value is the method on the wire
    and in stored check config.
    """

    GET = "GET"
    HEAD = "HEAD"
    POST = "POST"
    PUT = "PUT"
    PATCH = "PATCH"
    DELETE = "DELETE"
    OPTIONS = "OPTIONS"
    TRACE = "TRACE"
    CONNECT = "CONNECT"


class DnsRecordType(StrEnum):
    """Record type a DNS check queries — the set the agent's DNS check accepts
    (apps/agent/app/checks/dns.py VALID_RECORD_TYPES). Uppercase, as stored."""

    A = "A"
    AAAA = "AAAA"
    CNAME = "CNAME"
    MX = "MX"
    TXT = "TXT"
    NS = "NS"
    PTR = "PTR"
    SOA = "SOA"
    SRV = "SRV"
    CAA = "CAA"


class BulkCheckOutcome(StrEnum):
    """Outcome of one URL in a bulk check create."""

    SUCCESS = "success"
    FAILED = "failed"


class ArtifactContentType(StrEnum):
    """MIME type of a synthetic check's artifact — the types the agent uploads
    (screenshot PNG, Playwright trace zip). Closed on purpose: the console
    serves an artifact inline with this type, so an open set would let an agent
    upload ``text/html`` and run script on the console's origin."""

    PNG = "image/png"
    ZIP = "application/zip"


# What a check result reports as its status: the outcome, or a failure's error
# type (CheckResult.status).
CheckResultStatus = Literal["success", "failure"] | CheckErrorType


class CheckArtifactType(StrEnum):
    """Artifact captured during synthetic check execution."""

    SCREENSHOT = "screenshot"
    TRACE = "trace"
    VIDEO = "video"
    HAR = "har"


# ============================================================================
# Agents
# ============================================================================


class AgentStatus(StrEnum):
    """Runtime liveness state of an agent (computed, not stored long-term)."""

    ONLINE = "online"
    DEGRADED = "degraded"
    OFFLINE = "offline"
    UNKNOWN = "unknown"


class AssignmentMode(StrEnum):
    """How a check is distributed to agents (Check.assignment_mode)."""

    MANUAL = "manual"
    REPLICATE = "replicate"
    DISTRIBUTE = "distribute"


class AgentApprovalStatus(StrEnum):
    """Operator-controlled lifecycle state of an agent registration."""

    PENDING = "pending"
    ACTIVE = "active"
    PAUSED = "paused"
    DISABLED = "disabled"
    # Out of use but kept: no checks, hidden from lists, history kept, restorable.
    ARCHIVED = "archived"
    REJECTED = "rejected"


# Agents that take no checks or jobs: awaiting approval, refused, or out of use.
UNADMITTED_AGENT_STATUSES = frozenset(
    {
        AgentApprovalStatus.PENDING,
        AgentApprovalStatus.REJECTED,
        AgentApprovalStatus.ARCHIVED,
    }
)


class ClockState(StrEnum):
    """Where an agent's clock lead puts it (`app/core/clock_lead.py`); read
    back from `agents.clock_ahead_seconds`, never stored itself."""

    OK = "ok"
    FAST = "fast"
    REFUSING = "refusing"


# ============================================================================
# Jobs (server-dispatched work units)
# ============================================================================


class JobStatus(StrEnum):
    """Lifecycle state of a job from creation to terminal."""

    PENDING = "pending"
    ASSIGNED = "assigned"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobType(StrEnum):
    """Built-in job types dispatched to agents (or executed on the server)."""

    NETWORK_SCAN = "network_scan"
    NETWORK_DISCOVER = "network_discover"


class CheckRunStatus(StrEnum):
    """Where a run someone asked for stands."""

    WAITING = "waiting"  # for its agent to ask for it
    RUNNING = "running"
    FINISHED = "finished"  # it has a result, passed or failed
    FAILED = "failed"  # it has none, and `error` says why


class ScanCheckKind(StrEnum):
    """The checks a network scan's hosts can become, one kind per request."""

    PING = "ping"  # one ping check per host
    WEB = "web"  # one HTTP check per web port
    SSH = "ssh"  # one TCP check per SSH port
    DATABASE = "database"  # one TCP check per database port
    DNS = "dns"  # one DNS check per host with its DNS port open
    TCP = "tcp"  # one TCP check per open port no web, SSH or database one covers, or per port named


SERVER_RUNNER = "server"
"""UI/URL token for the server runner — a job with no assigned agent.

A job runs on a runner: a specific agent, or the server itself. This is the
token that names the second case in a filter query string or a URL, so it lives
with the other closed-set tokens rather than on the ORM model — the web layer
reads it without importing a model to do so.
"""


# ============================================================================
# Maintenance jobs (backend-internal cascading mutations — distinct from `jobs`)
# ============================================================================


class MaintenanceJobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class MaintenanceJobKind(StrEnum):
    AGENT_DELETE = "agent_delete"
    BULK_CHECK_DELETE = "bulk_check_delete"
    BULK_CHECK_TOGGLE = "bulk_check_toggle"
    BULK_CHECK_MODIFY = "bulk_check_modify"
    BULK_CHECK_IMPORT = "bulk_check_import"
    BULK_CHECK_CREATE = "bulk_check_create"
    STATUS_PAGE_DELETE = "status_page_delete"


class HeartbeatScheduleType(StrEnum):
    """Whose rules the lines of a heartbeat's schedule are read by."""

    CRON = "cron"
    ON_CALENDAR = "on_calendar"


class MaintenanceWindowKind(StrEnum):
    """How often a maintenance window opens (MaintenanceWindow.kind)."""

    ONCE = "once"
    WEEKLY = "weekly"


class MaintenanceWindowState(StrEnum):
    """Where a maintenance window stands. Not stored: read from its schedule."""

    OPEN = "open"
    UPCOMING = "upcoming"
    OVER = "over"


class Weekday(StrEnum):
    """A day a weekly maintenance window opens on, from Monday."""

    MONDAY = "monday"
    TUESDAY = "tuesday"
    WEDNESDAY = "wednesday"
    THURSDAY = "thursday"
    FRIDAY = "friday"
    SATURDAY = "saturday"
    SUNDAY = "sunday"


class ImportMode(StrEnum):
    """What an import does with a check whose name the agent already has."""

    MERGE = "merge"  # keep the agent's check; skip the imported one
    REPLACE = "replace"  # overwrite the agent's check with the imported one


# ============================================================================
# Alerts
# ============================================================================


class RegistrationKeyStatus(StrEnum):
    """Whether an agent registration key can still be used."""

    ACTIVE = "active"
    REVOKED = "revoked"


class AlertTriggerType(StrEnum):
    """Condition under which an alert rule fires."""

    STATUS_CHANGE = "status_change"
    THRESHOLD = "threshold"
    REPEATED_FAILURE = "repeated_failure"
    SSL_CERT_EXPIRY = "ssl_cert_expiry"
    # Evaluated on a schedule, not per result: they fire on the ABSENCE of data.
    NO_DATA = "no_data"
    AGENT_OFFLINE = "agent_offline"
    # About LuxSwirl itself, no check: never in v1's list of trigger types
    # (`schemas/alert_trigger_type_schema.py`), and served by routes of its own.
    PLATFORM_HEALTH = "platform_health"


class HeartbeatCallKind(StrEnum):
    """What a heartbeat's job says with a call."""

    START = "start"
    SUCCESS = "success"
    FAIL = "fail"
    # It gave its exit status: 0 is a good end.
    EXIT = "exit"
    # A note: it changes no state.
    LOG = "log"


class HeartbeatRunState(StrEnum):
    """One run of a heartbeat's job that said when it started."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    # Its end was never heard: another began, or the heartbeat was enabled again.
    LOST = "lost"


class UnusualRun(StrEnum):
    """How a run is unlike the others, by the time it took."""

    LONGER = "longer"
    SHORTER = "shorter"


class PlatformProblemKind(StrEnum):
    """What can be wrong with LuxSwirl itself, in the order it is told."""

    AGENT_NEAR_LIMIT = "agent_near_limit"
    AGENT_LOSING_RESULTS = "agent_losing_results"
    AGENT_BACKLOG = "agent_backlog"
    PROVIDER_FAILING = "provider_failing"
    JOB_FAILING = "job_failing"
    ALERTING_STUCK = "alerting_stuck"


class AgentRunState(StrEnum):
    """One run of an agent, from its start: whether it still runs, or how it ended."""

    RUNNING = "running"
    # It said that it was stopping.
    STOPPED = "stopped"
    # It said nothing: killed, or its host or its way to the server went down.
    SILENT = "silent"
    # Nobody knows: the server was refusing its heartbeats when it ended, or was a release
    # that keeps no runs.
    UNKNOWN = "unknown"


class StarterAlert(StrEnum):
    """An alert an install should have (`core/starter_alerts.py`). Not stored."""

    CHECK_DOWN = "check_down"
    AGENT_OFFLINE = "agent_offline"
    NO_DATA = "no_data"
    CERTIFICATE = "certificate"
    PLATFORM_HEALTH = "platform_health"


class AlertingFinding(StrEnum):
    """What the Alerting page finds that an install may have chosen, so an editor can
    accept it. What is broken (a provider, a job, an agent) is none of these."""

    UNCOVERED_CHECKS = "uncovered_checks"
    MISSING_CHECK_DOWN = "missing_check_down"
    MISSING_AGENT_OFFLINE = "missing_agent_offline"
    MISSING_NO_DATA = "missing_no_data"
    MISSING_CERTIFICATE = "missing_certificate"
    MISSING_PLATFORM_HEALTH = "missing_platform_health"


# ============================================================================
# Summary reports
# ============================================================================


class ReportFrequency(StrEnum):
    """How often a summary report goes out (SummaryReport.frequency)."""

    WEEKLY = "weekly"
    MONTHLY = "monthly"


class ReportScope(StrEnum):
    """Which checks a summary report is about (SummaryReport.scope)."""

    ALL = "all"
    TAGS = "tags"
    STATUS_PAGE = "status_page"


class ReportedState(StrEnum):
    """How a check stands in a summary report, the worst first. Not stored as a column:
    read from its health (`app/crud/_check_health.py`)."""

    DOWN = "down"
    NEVER = "never_reported"
    SILENT = "silent"
    DEGRADED = "degraded"
    LATE = "late"
    WAITING = "waiting"
    UP = "up"
    DISABLED = "disabled"


# ============================================================================
# Scheduler (background-job framework)
# ============================================================================


class SchedulerJobCategory(StrEnum):
    """Grouping for scheduler-managed background jobs."""

    CLEANUP = "cleanup"
    MONITORING = "monitoring"
    SYSTEM = "system"


class SchedulerTriggerType(StrEnum):
    """How a scheduler job's next run is determined."""

    INTERVAL = "interval"
    CRON = "cron"
    MANUAL = "manual"


class SchedulerExecutionStatus(StrEnum):
    """Outcome of a single scheduler-job execution — the values the scheduler
    actually writes (running while in flight; then success/warning/failed)."""

    RUNNING = "running"
    SUCCESS = "success"
    WARNING = "warning"
    FAILED = "failed"


# ============================================================================
# Settings
# ============================================================================


class SettingCategory(StrEnum):
    """Top-level grouping for runtime settings."""

    CHECK = "check"
    ALERT = "alert"
    SYSTEM = "system"
    JOB = "job"
    METRICS = "metrics"
    DATABASE = "database"
    GENERAL = "general"
    SECURITY = "security"


# ============================================================================
# Users
# ============================================================================


class SettingValueType(StrEnum):
    """Python type a setting's stored value carries (Setting.set_typed_value)."""

    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    STRING = "string"
    LIST = "list"
    DICT = "dict"


class StatementSort(StrEnum):
    """Which statements come first."""

    TOTAL = "total"
    MEAN = "mean"


class StatementStatsState(StrEnum):
    """Whether the database can say how long its statements took."""

    READY = "ready"
    # The server does not load the module, which takes a restart.
    NOT_LOADED = "not_loaded"
    # Loaded, and the extension is not created in this database.
    NOT_CREATED = "not_created"
    # Created by a PostgreSQL too old for the columns read here, and never updated.
    OUTDATED = "outdated"
    # There, and the database refused the read; the log says why.
    REFUSED = "refused"


class MCPDenialCode(StrEnum):
    """Why the MCP gate refused a tool call (ported from LuxPM's AuthorizationErrorCode)."""

    UNKNOWN_TOOL = "unknown_tool"  # no registry entry: denied by construction
    ROLE_INSUFFICIENT = "role_insufficient"  # the user's role is below the tool's
    SCOPE_INSUFFICIENT = "scope_insufficient"  # the token's scopes do not grant it


class AuditSurface(StrEnum):
    """Which token surface an audited call came in on."""

    MCP = "mcp"  # a tool call over /mcp
    API = "api"  # a request to /api/v1/admin


class AuditOutcome(StrEnum):
    """How an audited call ended, as the activity screens filter it."""

    SUCCESS = "success"  # answered without error
    ERROR = "error"  # failed, but was not refused
    DENIED = "denied"  # refused: the role or the token's scopes do not allow it


class ApiTokenAccess(StrEnum):
    """The scope presets the web form offers a new API token."""

    READ = "read"  # *:read
    WRITE = "write"  # *:read and *:write
    FULL = "full"  # *: everything the user's role allows


class UserRole(StrEnum):
    """Role granted to a user account; controls authorization."""

    ADMIN = "admin"
    EDITOR = "editor"
    VIEWER = "viewer"


# ============================================================================
# Display labels
# ============================================================================
# Per-enum display labels for form dropdowns and other UX surfaces. Filter
# dropdowns can derive labels mechanically from the value (title-case), but
# forms often need richer text (e.g. "Viewer - Read-only access"). Keeping the
# labels next to the enum classes makes drift visible in code review and the
# architecture tests assert every member has a label entry.

_USER_ROLE_LABELS: dict[UserRole, str] = {
    UserRole.ADMIN: "Admin - Full system access",
    UserRole.EDITOR: "Editor - Can manage checks and agents",
    UserRole.VIEWER: "Viewer - Read-only access",
}

_CHECK_TYPE_LABELS: dict[CheckType, str] = {
    CheckType.PING: "Ping",
    CheckType.HTTP: "HTTP",
    CheckType.TCP: "TCP",
    CheckType.JSON: "JSON",
    CheckType.DNS: "DNS",
    CheckType.MYSQL: "MySQL",
    CheckType.POSTGRES: "PostgreSQL",
    CheckType.SYNTHETIC: "Synthetic (Playwright)",
    CheckType.HEARTBEAT: "Heartbeat",
}

_STATEMENT_SORT_LABELS: dict[StatementSort, str] = {
    StatementSort.TOTAL: "Most time in total",
    StatementSort.MEAN: "Slowest on average",
}

_ENUM_LABEL_REGISTRY: dict[type[Enum], dict[Any, str]] = {
    UserRole: _USER_ROLE_LABELS,
    CheckType: _CHECK_TYPE_LABELS,
    StatementSort: _STATEMENT_SORT_LABELS,
}


def label_for(member: Enum) -> str:
    """Return the display label for an enum member.

    Falls back to a title-cased version of the value if the enum class has no
    registered label dict. Always returns a non-empty string — never raises.
    """
    labels = _ENUM_LABEL_REGISTRY.get(type(member))
    if labels is not None and member in labels:
        return labels[member]
    # Fallback: take the string value, replace underscores, title-case.
    raw = member.value if isinstance(member.value, str) else str(member.value)
    return raw.replace("_", " ").title()


def options_for(enum_cls: type[Enum]) -> list[dict[str, str]]:
    """Build a list of {value, label} dicts for every member of an enum class.

    Designed to be called from view services and passed straight to a Jinja
    context for iteration in <select> dropdowns:

        return {..., "role_options": options_for(UserRole)}

    Then in the template:

        {% for opt in role_options %}
        <option value="{{ opt.value }}">{{ opt.label }}</option>
        {% endfor %}
    """
    return [{"value": m.value, "label": label_for(m)} for m in enum_cls]
