"""
Custom exceptions for LuxSwirl application.
"""

from typing import Any

from pydantic import ValidationError

from app.shared.agent_protocol import RECOVERY_SECRET_REFUSED, REFUSAL_HEADER


def validation_message(exc: ValidationError) -> str:
    """A schema refusal as `<field>: <reason>` per error, without pydantic's input echo.

    An error on the whole model (no field) is its reason alone. A field left empty is said to
    be that: pydantic counts its characters.
    """
    parts = []
    for err in exc.errors(include_url=False, include_input=False):
        field = ".".join(str(part) for part in err["loc"])
        left_empty = (
            err["type"] == "string_too_short"
            and err.get("ctx", {}).get("min_length") == 1
        )
        reason = "it is empty, fill it in" if left_empty else err["msg"]
        parts.append(f"{field}: {reason}" if field else reason)
    return "; ".join(parts)


def value_error_message(exc: ValueError) -> str:
    """The text a page shows for a refusal: a schema's as field and reason, else its own."""
    if isinstance(exc, ValidationError):
        return validation_message(exc)
    return str(exc)


class LuxSwirlException(Exception):
    """Base exception for all LuxSwirl errors."""

    status_code = 500
    error_code = "INTERNAL_ERROR"
    # Response headers the error is rendered with.
    headers: dict[str, str] = {}

    def __init__(self, message: str, details: dict[str, Any] | None = None):
        self.message = message
        self.details = details or {}
        super().__init__(self.message)


class NotFoundException(LuxSwirlException):
    """Raised when a resource is not found."""

    status_code = 404
    error_code = "NOT_FOUND"


class AgentNotFoundException(NotFoundException):
    """Raised when an agent is not found."""

    def __init__(self, agent_id: str):
        super().__init__(
            message=f"Agent not found: {agent_id}",
            details={"agent_id": agent_id},
        )


class CheckNotFoundException(NotFoundException):
    """Raised when a check is not found."""

    def __init__(self, agent_id: str, check_name: str):
        super().__init__(
            message=f"Check not found: {agent_id}:{check_name}",
            details={"agent_id": agent_id, "check_name": check_name},
        )


class StatusPageNotFoundException(NotFoundException):
    """Raised when a status page is not found."""

    def __init__(self, identifier: str | int):
        super().__init__(
            message=f"Status page not found: {identifier}",
            details={"identifier": identifier},
        )


class SecretNotFoundException(NotFoundException):
    """Raised when no stored secret has the id."""

    def __init__(self, secret_id: object):
        super().__init__(
            message=f"Secret not found: {secret_id}",
            details={"secret_id": str(secret_id)},
        )


class ScriptNotFoundException(NotFoundException):
    """Raised when no shared script has the id."""

    def __init__(self, script_id: object):
        super().__init__(
            message=f"Shared script not found: {script_id}",
            details={"script_id": str(script_id)},
        )


class ScriptInUseException(LuxSwirlException):
    """Raised when a shared script that checks run is asked to be deleted."""

    status_code = 409
    error_code = "SCRIPT_IN_USE"

    def __init__(self, name: str, check_count: int):
        checks = "1 check runs" if check_count == 1 else f"{check_count} checks run"
        super().__init__(
            message=f"{checks} the shared script {name}: give each another first",
            details={"check_count": check_count},
        )


class SecretInUseException(LuxSwirlException):
    """Raised when a stored secret that checks refer to is asked to be deleted."""

    status_code = 409
    error_code = "SECRET_IN_USE"

    def __init__(self, name: str, check_count: int):
        checks = "1 check refers" if check_count == 1 else f"{check_count} checks refer"
        super().__init__(
            message=f"{checks} to the secret {name}: change them first",
            details={"check_count": check_count},
        )


class SchedulerJobNotFoundException(NotFoundException):
    """Raised when no scheduled job has the key."""

    def __init__(self, job_key: str):
        super().__init__(
            message=f"Job {job_key} not found", details={"job_key": job_key}
        )


class SchedulerJobBusyException(LuxSwirlException):
    """Raised when a job is asked to run while a run of it holds its lease."""

    status_code = 409
    error_code = "JOB_RUNNING"

    def __init__(self, job_key: str):
        super().__init__(
            message=f"Job {job_key} is running; try again when it ends",
            details={"job_key": job_key},
        )


class JobNotFoundException(NotFoundException):
    """Raised when no agent job has the id."""

    def __init__(self, job_id: object):
        super().__init__(
            message=f"Job not found: {job_id}", details={"job_id": str(job_id)}
        )


class JobFinishedException(LuxSwirlException):
    """Raised when a job asked to change has already finished."""

    status_code = 409
    error_code = "JOB_FINISHED"

    def __init__(self, job_id: object):
        super().__init__(
            message=f"Job {job_id} has already finished",
            details={"job_id": str(job_id)},
        )


class MaintenanceJobStartedException(LuxSwirlException):
    """Raised when a maintenance job asked to be cancelled is no longer queued.

    A running job commits its entries as it goes, so stopping one would leave it
    half applied: only a queued job is cancelled.
    """

    status_code = 409
    error_code = "JOB_STARTED"

    def __init__(self, job_id: object):
        super().__init__(
            message=(
                f"Maintenance job {job_id} has already started; "
                "only a queued job can be cancelled"
            ),
            details={"job_id": str(job_id)},
        )


class MaintenanceWindowNotFoundException(NotFoundException):
    """Raised when no maintenance window has the id."""

    def __init__(self, window_id: object):
        super().__init__(
            message=f"Maintenance window not found: {window_id}",
            details={"window_id": str(window_id)},
        )


class MaintenanceWindowNotOpenException(LuxSwirlException):
    """Raised by ending a maintenance window that is not open."""

    status_code = 409
    error_code = "WINDOW_NOT_OPEN"

    def __init__(self) -> None:
        super().__init__(message="The maintenance window is not open now")


class SummaryReportNotFoundException(NotFoundException):
    """Raised when no summary report has the id."""

    def __init__(self, report_id: object):
        super().__init__(
            message=f"Summary report not found: {report_id}",
            details={"report_id": str(report_id)},
        )


class SummaryReportUnderWayException(LuxSwirlException):
    """Raised by asking for a report to be sent while one asked for is on its way."""

    status_code = 409
    error_code = "REPORT_UNDER_WAY"

    def __init__(self) -> None:
        super().__init__(
            message="This report was asked for already and is on its way: read the last "
            "one to see how it went"
        )


class OutageNotOngoingException(LuxSwirlException):
    """Raised by acknowledging an outage, or taking that back, when it is over or
    another has taken its place since it was read."""

    status_code = 409
    error_code = "OUTAGE_NOT_ONGOING"

    def __init__(self) -> None:
        super().__init__(
            message="That outage is over, so who is on it was not changed. Look again: the "
            "check may be down anew"
        )


class StaleMaintenanceWindowException(LuxSwirlException):
    """Raised by saving a form of a maintenance window that was changed or ended since
    the form was opened: the times it holds may open the window again."""

    status_code = 409
    error_code = "STALE_WINDOW"

    def __init__(self) -> None:
        super().__init__(
            message=(
                "This window was changed or ended since the form was opened, so "
                "nothing was saved. Open the form again"
            )
        )


class UserNotFoundException(NotFoundException):
    """Raised when no user has the id."""

    def __init__(self, user_id: object):
        super().__init__(
            message=f"User not found: {user_id}", details={"user_id": str(user_id)}
        )


class LastActiveAdminException(LuxSwirlException):
    """Raised by a change that would leave no active admin to sign in."""

    status_code = 409
    error_code = "LAST_ACTIVE_ADMIN"


class ApiTokenLimitException(LuxSwirlException):
    """Raised when a user already holds as many live API tokens as one may."""

    status_code = 409
    error_code = "API_TOKEN_LIMIT"


class DuplicateResourceException(LuxSwirlException):
    """Raised when attempting to create a duplicate resource."""

    status_code = 409
    error_code = "DUPLICATE_RESOURCE"


class CheckNameTakenException(DuplicateResourceException):
    """Raised when a check would share its name with another check of its agent:
    an import merges by name, and the metrics name a check by its agent and name."""

    error_code = "CHECK_NAME_TAKEN"

    def __init__(self, display_name: str):
        super().__init__(
            message=(
                f"This agent already has a check named '{display_name}': "
                "give the check a name of its own"
            ),
            details={"display_name": display_name},
        )


class CheckSharesSeriesException(CheckNameTakenException):
    """Raised when a check would run on an agent beside another check of its
    name, type and target host: the two would write one metrics series."""

    def __init__(self, display_name: str, agent_name: str):
        DuplicateResourceException.__init__(
            self,
            message=(
                f"Agent '{agent_name}' already runs a check named '{display_name}' "
                "of the same type and target, so their metrics would be one "
                "series: give the check a name of its own"
            ),
            details={"display_name": display_name, "agent": agent_name},
        )


class MaintenanceJobQueuedException(DuplicateResourceException):
    """Raised when another user's job for the same target is queued or running.

    A request never rides on another user's job (its owner could cancel it),
    so it is refused, naming the job, until that job ends.
    """

    error_code = "JOB_QUEUED"

    def __init__(self, description: str, job_id: object):
        article = "An" if description[:1].lower() in "aeiou" else "A"
        super().__init__(
            message=(
                f"{article} {description} of this target is already queued "
                f"(job {job_id})"
            ),
            details={"job_id": str(job_id)},
        )


class MaintenanceTargetBusyException(DuplicateResourceException):
    """Raised when jobs for a target keep starting and ending as a request is
    queued, so it is neither queued nor answered with a job of its own."""

    error_code = "TARGET_BUSY"

    def __init__(self) -> None:
        super().__init__(
            message="This target is busy with another job; try again",
        )


class CheckBusyException(LuxSwirlException):
    """Raised when a change must hold checks that another transaction is
    changing; nothing was changed, and the change can be sent again."""

    status_code = 409
    error_code = "CHECK_BUSY"

    def __init__(self) -> None:
        super().__init__(
            message=(
                "A check in this change is being changed by another request, "
                "so nothing was changed. Try again."
            ),
        )


class AgentBusyException(LuxSwirlException):
    """Raised when an agent's request finds its agent, or the checks it reports, held
    by another write (a delete of them, say) for longer than a request waits. A 503,
    which every agent takes for a passing trouble: it keeps what it sent, and sends it
    again."""

    status_code = 503
    error_code = "AGENT_BUSY"
    headers = {"Retry-After": "1"}

    def __init__(self) -> None:
        super().__init__(
            message=(
                "This agent is being changed by another request, so nothing was "
                "taken. Send it again."
            ),
        )


class HeartbeatBusyException(LuxSwirlException):
    """Raised when a heartbeat's call finds its check held by another write for longer
    than a request waits. A 503, which what sends a job's call tries again, as
    `curl --retry` does; it gives a 409 up, and the call would count as missed."""

    status_code = 503
    error_code = "HEARTBEAT_BUSY"
    headers = {"Retry-After": "1"}

    def __init__(self) -> None:
        super().__init__(
            message=(
                "This heartbeat's check is being changed by another request, "
                "so the call was not taken. Send it again."
            ),
        )


class ReportsBusyException(LuxSwirlException):
    """Raised when as many reports are being read as the server reads at once, and none
    ended while this one waited (`core/long_reading.py`)."""

    status_code = 503
    error_code = "REPORTS_BUSY"
    headers = {"Retry-After": "30"}

    def __init__(self) -> None:
        super().__init__(
            message=(
                "Other reports are being read now, and the server reads a few at once. "
                "Try again in a minute."
            ),
        )


class HeartbeatGroupFullException(LuxSwirlException):
    """Raised when a call would make a heartbeat in a group that holds its most."""

    status_code = 409
    error_code = "HEARTBEAT_GROUP_FULL"


class CheckRunLimitException(LuxSwirlException):
    """Raised when a user, or an agent, has as many runs asked for as it may."""

    status_code = 429
    error_code = "TOO_MANY_CHECK_RUNS"

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message=message)
        self.headers = {"Retry-After": str(retry_after)}


class LoginBusyException(LuxSwirlException):
    """Raised when a sign-in waited too long behind other sign-ins for the same
    username (they are judged one at a time, so the lockout sees every guess), or
    behind a request still running on the session it ends."""

    status_code = 429
    error_code = "LOGIN_BUSY"

    def __init__(
        self,
        message: str = (
            "Too many sign-in attempts for this username at once. "
            "Try again in a moment."
        ),
    ) -> None:
        super().__init__(message=message)


class StalePageException(LuxSwirlException):
    """Raised when an edit names a status page item by its position on a version
    of the page that has since changed, so the position may name another item."""

    status_code = 409
    error_code = "STALE_PAGE"


class StaleFormException(LuxSwirlException):
    """Raised when a form is saved over a change made since it was opened, which it
    would undo."""

    status_code = 409
    error_code = "STALE_FORM"


class FindingChangedException(LuxSwirlException):
    """Raised when a finding of the Alerting page is accepted that says something else
    by now than what was read."""

    status_code = 409
    error_code = "FINDING_CHANGED"


class ValidationException(LuxSwirlException):
    """Raised when validation fails."""

    status_code = 422
    error_code = "VALIDATION_ERROR"


class SlowNamesException(ValidationException):
    """Raised when a request's checks name hosts whose names take too long to look up."""


class NothingCreatedException(ValidationException):
    """Raised when a bulk create is refused before it made any check."""


class StoredListUnreadException(LuxSwirlException):
    """Raised once what the request asked for is stored and its page's list could not be
    read again: the request did what it was asked, and `message` says what."""

    status_code = 200


class UnsupportedMediaTypeException(LuxSwirlException):
    """Raised when a request body is in a format or charset the app does not take."""

    status_code = 415
    error_code = "UNSUPPORTED_MEDIA_TYPE"


class DatabaseException(LuxSwirlException):
    """Raised when database operations fail."""

    status_code = 500
    error_code = "DATABASE_ERROR"


class UnreadableEncryptedValuesException(DatabaseException):
    """Stored encrypted values the configured field-encryption key cannot read:
    the server refuses to start rather than serve or write beside them."""

    error_code = "UNREADABLE_ENCRYPTED_VALUES"


class AuthenticationException(LuxSwirlException):
    """Raised when authentication fails."""

    status_code = 401
    error_code = "AUTHENTICATION_FAILED"


class SessionEndedException(AuthenticationException):
    """Raised as a web request commits when its session ended while it ran: the
    visitor is sent to sign in, and nothing the request did is kept."""

    def __init__(self) -> None:
        super().__init__("Your session ended: sign in again")


class ApiTokenEndedException(AuthenticationException):
    """Raised as an API or MCP call commits when what let it in changed while it ran:
    its token was revoked or expired, or its user was disabled or given another role."""

    headers = {"WWW-Authenticate": "Bearer"}

    def __init__(self) -> None:
        super().__init__(
            "The API token was revoked or its user changed while the call ran, "
            "so nothing was changed"
        )


class RecoverySecretRefusedException(AuthenticationException):
    """An agent's recovery secret (or the agent it names) is refused: marked
    with the agent protocol's refusal header, which tells the agent it can
    never recover a key with it and must register again."""

    headers = {REFUSAL_HEADER: RECOVERY_SECRET_REFUSED}


class AuthorizationException(LuxSwirlException):
    """Raised when authorization fails."""

    status_code = 403
    error_code = "AUTHORIZATION_FAILED"


class TokenScopeException(AuthorizationException):
    """Raised when a call turns out to need a scope its API token does not grant,
    which what is stored decides, not the route or the body."""

    def __init__(self, message: str, required_scope: str) -> None:
        super().__init__(message)
        self.required_scope = required_scope


class StatementStatsUnavailableException(LuxSwirlException):
    """Raised when the database's statement figures cannot be started afresh."""

    status_code = 409
    error_code = "STATEMENT_STATS_UNAVAILABLE"

    def __init__(self, reason: str):
        super().__init__(message=f"pg_stat_statements cannot be reset: {reason}")
