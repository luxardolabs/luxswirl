"""What kind of failure a check result is: the vocabulary the agent reports as
a result's `error_kind`, with its broad category as `error_type`, beside the
free-text `error`.

The categories (`CheckErrorType`) are the six every release takes, so a report
from this agent is stored whole by an older server, which ignores
`error_kind`. They are kept for that alone: a category can say less than the kind
(`unknown_error` for `content_mismatch`) or seem to say another thing (`timeout_error`
for `latency_limit`), so a reader goes by the kind. The kinds (`CheckFailureKind`) grow from release to release: a
server reads one it does not know as no kind.

The server keeps its own copy of both enums in its model module
(`app/models/enum_model.py`, where its enums live); a server test holds the two
to the same values.

The error text quotes what the target, its resolver or its database said, so a
reader who does not hold the check's credentials is shown the kind instead
(the server's `app.core.check_failure`). The kind is decided by the agent's own
code, never by text a target sent.
"""

from enum import StrEnum


class CheckFailureKind(StrEnum):
    """Category of a failed check result."""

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
    takes: each `CheckFailureKind` falls in one (`error_category`)."""

    TIMEOUT_ERROR = "timeout_error"
    CONNECTION_ERROR = "connection_error"
    DATABASE_ERROR = "database_error"
    QUERY_ERROR = "query_error"
    AUTHENTICATION_ERROR = "authentication_error"
    UNKNOWN_ERROR = "unknown_error"


_CATEGORY: dict[CheckFailureKind, CheckErrorType] = {
    CheckFailureKind.TIMEOUT_ERROR: CheckErrorType.TIMEOUT_ERROR,
    CheckFailureKind.SLOW_RESPONSE: CheckErrorType.TIMEOUT_ERROR,
    CheckFailureKind.LATENCY_LIMIT: CheckErrorType.TIMEOUT_ERROR,
    CheckFailureKind.CONNECTION_ERROR: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.CONNECTION_REFUSED: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.NAME_UNRESOLVED: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.TLS_ERROR: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.BLOCKED: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.HOST_UNREACHABLE: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.DNS_NO_NAMESERVERS: CheckErrorType.CONNECTION_ERROR,
    CheckFailureKind.DATABASE_ERROR: CheckErrorType.DATABASE_ERROR,
    CheckFailureKind.QUERY_ERROR: CheckErrorType.QUERY_ERROR,
    CheckFailureKind.DNS_NXDOMAIN: CheckErrorType.QUERY_ERROR,
    CheckFailureKind.DNS_NO_ANSWER: CheckErrorType.QUERY_ERROR,
    CheckFailureKind.DNS_ERROR: CheckErrorType.QUERY_ERROR,
    CheckFailureKind.AUTHENTICATION_ERROR: CheckErrorType.AUTHENTICATION_ERROR,
    CheckFailureKind.HTTP_STATUS: CheckErrorType.UNKNOWN_ERROR,
    CheckFailureKind.CONTENT_MISMATCH: CheckErrorType.UNKNOWN_ERROR,
    CheckFailureKind.INVALID_RESPONSE: CheckErrorType.UNKNOWN_ERROR,
    CheckFailureKind.INVALID_CONFIG: CheckErrorType.UNKNOWN_ERROR,
    CheckFailureKind.AGENT_NO_PROCESS: CheckErrorType.UNKNOWN_ERROR,
    CheckFailureKind.UNKNOWN_ERROR: CheckErrorType.UNKNOWN_ERROR,
}


def error_category(kind: CheckFailureKind | None) -> CheckErrorType | None:
    """The category `kind` falls in; None for none."""
    return None if kind is None else _CATEGORY[kind]


def result_error_fields(kind: CheckFailureKind | None) -> dict[str, str]:
    """A failed result's `error_type` (its category) and `error_kind`, as the
    agent sends them; nothing for no kind."""
    if kind is None:
        return {}
    return {"error_type": _CATEGORY[kind].value, "error_kind": kind.value}
