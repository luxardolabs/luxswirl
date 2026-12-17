"""A failed result's kind as a reader who does not hold the check's credentials
is shown it, in place of its error's text.

The agent reports each failure's kind (`CheckFailureKind`) beside the error, which
quotes what the target, its resolver or its database said. The kind is decided
by the agent's code, so its label here is the server's own text and holds
nothing the target sent.
"""

from app.models.enum_model import CheckErrorType, CheckFailureKind

ERROR_TYPE_SHOWN: dict[CheckFailureKind, str] = {
    CheckFailureKind.TIMEOUT_ERROR: "Timed out",
    CheckFailureKind.CONNECTION_ERROR: "Connection failed",
    CheckFailureKind.CONNECTION_REFUSED: "Connection refused",
    CheckFailureKind.NAME_UNRESOLVED: "Host name could not be resolved",
    CheckFailureKind.TLS_ERROR: "TLS handshake failed",
    CheckFailureKind.BLOCKED: "Target blocked by network protection",
    CheckFailureKind.INVALID_CONFIG: "Invalid check configuration",
    CheckFailureKind.HTTP_STATUS: "Unexpected HTTP status",
    CheckFailureKind.SLOW_RESPONSE: "Response slower than allowed",
    CheckFailureKind.CONTENT_MISMATCH: "Response did not match what the check expects",
    CheckFailureKind.INVALID_RESPONSE: "Response could not be read",
    CheckFailureKind.HOST_UNREACHABLE: "Host unreachable",
    CheckFailureKind.DNS_NXDOMAIN: "Domain does not exist",
    CheckFailureKind.DNS_NO_ANSWER: "No records of the requested type",
    CheckFailureKind.DNS_NO_NAMESERVERS: "No nameserver answered",
    CheckFailureKind.DNS_ERROR: "DNS query failed",
    CheckFailureKind.DATABASE_ERROR: "Database error",
    CheckFailureKind.QUERY_ERROR: "Query failed",
    CheckFailureKind.AUTHENTICATION_ERROR: "Authentication failed",
    CheckFailureKind.UNKNOWN_ERROR: "Check failed",
}


_CATEGORY: dict[CheckFailureKind, CheckErrorType] = {
    CheckFailureKind.TIMEOUT_ERROR: CheckErrorType.TIMEOUT_ERROR,
    CheckFailureKind.SLOW_RESPONSE: CheckErrorType.TIMEOUT_ERROR,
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
    CheckFailureKind.UNKNOWN_ERROR: CheckErrorType.UNKNOWN_ERROR,
}


def error_category(error_type: CheckFailureKind | None) -> CheckErrorType | None:
    """The category `error_type` falls in, as the admin API's `error_type` names
    it; None for none."""
    return None if error_type is None else _CATEGORY[error_type]


def stored_kind(value: str | None) -> CheckFailureKind | None:
    """The kind a stored `error_kind` names, or None when it names none in this
    release's vocabulary (a kind a later release added, read after a rollback)."""
    if value is None:
        return None
    try:
        return CheckFailureKind(value)
    except ValueError:
        return None


def shown_error_type(error_kind: str | None) -> str | None:
    """The label of `error_kind` (a stored kind, as the enum or its value), or
    None when it names no kind in the vocabulary."""
    kind = stored_kind(error_kind)
    return None if kind is None else ERROR_TYPE_SHOWN[kind]
