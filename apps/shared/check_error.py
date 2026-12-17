"""What kind of failure a check result is: the closed vocabulary the agent
reports as a result's `error_type` and the server stores beside its free-text
`error`.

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
    UNKNOWN_ERROR = "unknown_error"
