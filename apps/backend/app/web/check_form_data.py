"""What the check form's fields ask for: the check to make, the changes of an edit or a
clone, and the checks of a list of URLs.
"""

import json
from collections.abc import Collection
from typing import Any, cast
from uuid import UUID

from fastapi import Request

from app.core.check_config import TYPE_FIELDS
from app.core.exceptions import ValidationException
from app.models.enum_model import CheckType, HttpMethod
from app.schemas.check_assertion_schema import as_stored, require_assertions_bounded
from app.schemas.check_schema import (
    DEFAULT_RETRY_INTERVAL_SECONDS,
    BulkCheckCreateRequest,
    CheckCreate,
    CheckUpdate,
    CheckView,
)
from app.shared.logger import get_logger

logger = get_logger("luxswirl.web.services.checks")

# The form's settings of any check type that a field left blank clears.
_CLEARED_WHEN_BLANK = (
    "tags",
    "depends_on_check_id",
    "resend_notification_after",
    "timeout_seconds",
    "retry_attempts",
    "retry_interval_seconds",
    "latency_warn_ms",
    "latency_fail_ms",
)

# What an edit or a clone reads from the form by itself; the rest it takes as is.
_READ_APART = (
    "agent_id",
    "alert_ids",
    "check_type",
    "display_name",
    "offered_global_ids",
    "port",
)


# What the create form posts beside the check itself.
_NOT_THE_CHECKS = ("agent_id", "alert_ids", "interval", "offered_global_ids")


def created_check(form_kwargs: dict[str, Any]) -> CheckCreate:
    """The check the create form asks for."""
    return transform_form_data(
        interval=form_kwargs["interval"],
        **{n: v for n, v in form_kwargs.items() if n not in _NOT_THE_CHECKS},
    )


def _one_line_break(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _as_stored_text(sent: str | None, stored: str | None) -> str | None:
    """The text a form sent, or the one stored when only their line breaks differ."""
    same = _one_line_break(sent) == _one_line_break(stored)
    return stored if same else sent


def as_shown(form_kwargs: dict[str, Any], shown: CheckView) -> dict[str, Any]:
    """The form's fields, each assertion, and the body, nobody changed as the check
    `shown` has it: a browser posts every line break one way."""
    asserted = form_kwargs.get("assertions")
    return {
        **form_kwargs,
        "assertions": asserted and as_stored(asserted, shown.assertions),
        "body": _as_stored_text(form_kwargs.get("body"), shown.body),
    }


async def form_changes(
    request: Request,
    form_kwargs: dict[str, Any],
    *,
    display_name: str | None,
    check_type: str | None,
    shown: CheckView,
) -> CheckUpdate:
    """What the edit or the clone form of the check `shown` asks for: every field
    it shows, and the settings it was sent blank. `check_type` is None when the
    type stays."""
    shown_type = form_kwargs["check_type"]
    form_kwargs = as_shown(form_kwargs, shown)
    return transform_form_data_for_update(
        display_name=display_name,
        check_type=check_type,
        # Every panel can post the DNS panel's port, whatever its type.
        port=form_kwargs.get("port") if shown_type == CheckType.DNS else None,
        cleared=await _cleared_fields(request, shown_type),
        **{n: v for n, v in form_kwargs.items() if n not in _READ_APART},
    )


def _tags(tags: list[str] | None) -> list[str] | None:
    """
    The tags the form posted, one a field.

    Args:
        tags: The posted fields; one blank field means no tags

    Returns:
        List of trimmed tags or None if empty
    """
    return [t.strip() for t in tags or () if t.strip()] or None


def _optional_int(value: str | None) -> int | None:
    """
    Parse optional integer from form string.

    Args:
        value: String value from form (may be empty)

    Returns:
        Parsed integer or None if empty/invalid
    """
    if not value:
        return None
    try:
        return int(value)
    except ValueError, TypeError:
        return None


def _milliseconds(value: str | None) -> int | None:
    """A latency limit as it was typed; None for a blank one.

    Raises:
        ValidationException: It is no whole number.
    """
    typed = (value or "").strip()
    if not typed:
        return None
    try:
        return int(typed)
    except ValueError as error:
        raise ValidationException(
            "A latency limit is a whole number of milliseconds"
        ) from error


def _agent_selector(agent_selector: str | None) -> dict[str, Any] | None:
    """
    Parse agent selector JSON string.

    Args:
        agent_selector: JSON string from form

    Returns:
        Parsed dict or None if empty/invalid
    """
    if not agent_selector:
        return None
    try:
        return cast(dict[str, str] | None, json.loads(agent_selector))
    except json.JSONDecodeError:
        logger.warning(
            "Invalid agent_selector JSON",
            extra={"agent_selector": agent_selector},
        )
        return None


def transform_form_data(
    display_name: str,
    check_type: str,
    target: str,
    enabled: bool,
    interval: int,
    tags: list[str] | None = None,
    # HTTP fields
    http_method: str | None = None,
    expected_status: int | None = None,
    accepted_statuses: list[str] | None = None,
    assertions: list[dict[str, Any]] | None = None,
    keep_failed_answer: bool | None = None,
    tls: bool | None = None,
    # JSON fields
    json_path: str | None = None,
    expected_value: str | None = None,
    # Synthetic fields
    script_code: str | None = None,
    # DNS fields
    record_type: str | None = None,
    nameserver: str | None = None,
    port: str | None = None,
    expect_value: str | None = None,
    # Database fields
    connection_string: str | None = None,
    query: str | None = None,
    # Assignment fields
    assignment_mode: str = "manual",
    agent_selector: str | None = None,
    # Advanced settings
    description: str | None = None,
    timeout_seconds: str | None = None,
    verify_ssl: bool = True,
    retry_attempts: str | None = None,
    retry_interval_seconds: str | None = None,
    resend_notification_after: str | None = None,
    latency_warn_ms: str | None = None,
    latency_fail_ms: str | None = None,
    depends_on_check_id: UUID | None = None,
    # What the check sends (`headers`, `body`, `connect_to`) and its script is given
    # (`script_ref`, `script_params`, `script_secrets`), as its schema takes it
    **sent: Any,
) -> CheckCreate:
    """
    Transform web form data into CheckCreate schema.

    Handles all parsing, type conversion, and validation of form data.
    This eliminates duplicated transformation logic across endpoints.

    Args:
        display_name: Check display name
        check_type: Check type (http, dns, mysql, etc.)
        target: Check target (URL, hostname, etc.)
        enabled: Whether check is enabled
        interval: Check interval in seconds
        tags: The tags, one an item
        ... (all other form fields)

    Returns:
        CheckCreate schema ready for service layer
    """
    # Parse complex fields
    tags_list = _tags(tags)
    agent_selector_dict = _agent_selector(agent_selector)

    # Parse optional integers
    timeout_seconds_int = _optional_int(timeout_seconds)
    retry_attempts_int = _optional_int(retry_attempts)
    retry_interval_seconds_int = _optional_int(retry_interval_seconds)
    resend_notification_after_int = _optional_int(resend_notification_after)
    port_int = _optional_int(port)

    # Build kwargs - only include retry_interval_seconds if provided
    # (it has a default in schema, passing None breaks Pydantic validation)
    kwargs: dict[str, Any] = {
        "display_name": display_name,
        "check_type": check_type,
        "target": target,
        "enabled": enabled,
        "interval_seconds": interval,
        "http_method": http_method,
        "expected_status": expected_status,
        "accepted_statuses": accepted_statuses,
        "assertions": assertions,
        "keep_failed_answer": keep_failed_answer,
        "tls": tls,
        **sent,
        "json_path": json_path,
        "expected_value": expected_value,
        "script_code": script_code if script_code else None,
        "tags": tags_list,
        "assignment_mode": assignment_mode,
        "agent_selector": agent_selector_dict,
        # DNS-specific fields
        "record_type": record_type,
        "nameserver": nameserver,
        # Every panel posts the DNS panel's port, hidden or not.
        "port": port_int if check_type == CheckType.DNS else None,
        "expect_value": expect_value,
        # Database check fields (MySQL/Postgres)
        "connection_string": connection_string,
        "query": query,
        # Advanced settings
        "description": description if description else None,
        "timeout_seconds": timeout_seconds_int,
        "verify_ssl": verify_ssl,
        "retry_attempts": retry_attempts_int,
        "resend_notification_after": resend_notification_after_int,
        "latency_warn_ms": _milliseconds(latency_warn_ms),
        "latency_fail_ms": _milliseconds(latency_fail_ms),
        "depends_on_check_id": depends_on_check_id,
    }

    # Only pass retry_interval_seconds if not None (has schema default of 30)
    if retry_interval_seconds_int is not None:
        kwargs["retry_interval_seconds"] = retry_interval_seconds_int

    return CheckCreate(**kwargs)


async def _cleared_fields(request: Request, check_type: str) -> set[str]:
    """The settings a check of `check_type` has that the form sent blank. A
    blank field reads as one not sent once it is parsed, and one not sent
    keeps the check's value, so this reads the form as posted."""
    form = await request.form()
    blank = {
        field
        for field in (*TYPE_FIELDS.get(check_type, ()), *_CLEARED_WHEN_BLANK)
        if form.get(field) == ""
    }
    if form.getlist("assertion_op"):
        # Each assertion has a row; the blank field says there are no others.
        blank.discard("assertions")
    if any(form.getlist("script_secrets")):
        # A box is ticked; the blank field says the form shows them.
        blank.discard("script_secrets")
    # The one Expected Status field holds either rule.
    return blank | ({"accepted_statuses"} if "expected_status" in blank else set())


def transform_form_data_for_update(
    display_name: str | None = None,
    target: str | None = None,
    enabled: bool | None = None,
    interval: int | None = None,
    tags: list[str] | None = None,
    # HTTP fields
    http_method: str | None = None,
    expected_status: int | None = None,
    accepted_statuses: list[str] | None = None,
    assertions: list[dict[str, Any]] | None = None,
    keep_failed_answer: bool | None = None,
    tls: bool | None = None,
    # JSON fields
    json_path: str | None = None,
    expected_value: str | None = None,
    # Synthetic fields
    script_code: str | None = None,
    # DNS fields
    record_type: str | None = None,
    nameserver: str | None = None,
    port: str | None = None,
    expect_value: str | None = None,
    # Database fields
    connection_string: str | None = None,
    query: str | None = None,
    # Assignment fields
    assignment_mode: str | None = None,
    agent_selector: str | None = None,
    # Advanced settings
    description: str | None = None,
    timeout_seconds: str | None = None,
    verify_ssl: bool | None = None,
    retry_attempts: str | None = None,
    retry_interval_seconds: str | None = None,
    resend_notification_after: str | None = None,
    latency_warn_ms: str | None = None,
    latency_fail_ms: str | None = None,
    depends_on_check_id: UUID | None = None,
    check_type: str | None = None,
    cleared: Collection[str] = (),
    # What the check sends (`headers`, `body`, `connect_to`) and its script is given
    # (`script_ref`, `script_params`, `script_secrets`), as its schema takes it
    **sent: Any,
) -> CheckUpdate:
    """
    Transform web form data into CheckUpdate schema.

    Similar to transform_form_data but for updates (all fields optional).

    Args:
        ... (all form fields, all optional)
        check_type: The type the check changes to, when it changes
        cleared: The settings whose field was sent blank (`_cleared_fields`)

    Returns:
        CheckUpdate schema ready for service layer
    """
    # Parse complex fields if provided
    tags_list = _tags(tags)
    agent_selector_dict = (
        _agent_selector(agent_selector) if agent_selector is not None else None
    )

    # Parse optional integers
    timeout_seconds_int = _optional_int(timeout_seconds)
    retry_attempts_int = _optional_int(retry_attempts)
    retry_interval_seconds_int = _optional_int(retry_interval_seconds)
    resend_notification_after_int = _optional_int(resend_notification_after)
    port_int = _optional_int(port)

    # Only the fields the form provided are set: CheckUpdate is a partial
    # update, and a field left unset keeps the check's current value.
    provided: dict[str, Any] = {
        "display_name": display_name,
        "check_type": check_type,
        "target": target,
        "enabled": enabled,
        "interval_seconds": interval,
        "http_method": http_method,
        "expected_status": expected_status,
        "accepted_statuses": accepted_statuses,
        "assertions": assertions,
        "keep_failed_answer": keep_failed_answer,
        "tls": tls,
        **sent,
        "json_path": json_path,
        "expected_value": expected_value,
        "tags": tags_list,
        "assignment_mode": assignment_mode,
        "agent_selector": agent_selector_dict,
        "record_type": record_type,
        "nameserver": nameserver,
        "port": port_int,
        "expect_value": expect_value,
        "connection_string": connection_string,
        "query": query,
        "timeout_seconds": timeout_seconds_int,
        "verify_ssl": verify_ssl,
        "retry_attempts": retry_attempts_int,
        "retry_interval_seconds": retry_interval_seconds_int,
        "resend_notification_after": resend_notification_after_int,
        "latency_warn_ms": _milliseconds(latency_warn_ms),
        "latency_fail_ms": _milliseconds(latency_fail_ms),
        "depends_on_check_id": depends_on_check_id,
    }
    update_data = {k: v for k, v in provided.items() if v is not None}
    update_data.update(dict.fromkeys(cleared))
    if "retry_interval_seconds" in cleared:
        # Every check holds one: cleared, it is the default again.
        update_data["retry_interval_seconds"] = DEFAULT_RETRY_INTERVAL_SECONDS
    # A submitted-but-empty script or description clears the field.
    if script_code is not None:
        update_data["script_code"] = script_code or None
    if description is not None:
        update_data["description"] = description or None

    return CheckUpdate(**update_data)


def build_bulk_requests(
    bulk_item_urls: list[str],
    bulk_item_names: list[str],
    interval: int,
    enabled: bool,
    tags: list[str] | None = None,
    expected_status: int | None = None,
    http_method: str | None = None,
    verify_ssl: bool = True,
    timeout_seconds: str | None = None,
    retry_attempts: str | None = None,
    retry_interval_seconds: str | None = None,
    resend_notification_after: str | None = None,
    latency_warn_ms: str | None = None,
    latency_fail_ms: str | None = None,
    accepted_statuses: list[str] | None = None,
    assertions: list[dict[str, Any]] | None = None,
    keep_failed_answer: bool | None = None,
) -> list[BulkCheckCreateRequest]:
    """
    Build bulk check create requests from form data.

    Args:
        bulk_item_urls: List of URLs from form
        bulk_item_names: List of display names from form
        interval: Check interval in seconds
        enabled: Whether checks are enabled
        tags: The tags, one an item
        ... (other form fields)

    Returns:
        List of BulkCheckCreateRequest objects
    """
    # Parse shared fields
    tags_list = _tags(tags)
    timeout_seconds_int = _optional_int(timeout_seconds) or 10
    retries = _optional_int(retry_attempts)
    retry_interval = _optional_int(retry_interval_seconds)
    resend_after = _optional_int(resend_notification_after)

    # The form posts the method as text; an unknown one is refused here (ValueError),
    # as the request schema would refuse it.
    method = http_method.strip().upper() if http_method else ""
    http_method_enum = HttpMethod(method) if method else None

    # Each check reads the assertions they share again.
    require_assertions_bounded([{"assertions": assertions}] * len(bulk_item_urls))

    # Build requests
    bulk_requests = []
    for url, display_name in zip(bulk_item_urls, bulk_item_names, strict=False):
        req = BulkCheckCreateRequest(
            url=url,
            display_name=display_name.strip() if display_name else None,
            interval_seconds=interval,
            timeout_seconds=timeout_seconds_int,
            enabled=enabled,
            tags=tags_list,
            expected_status=expected_status if expected_status else None,
            accepted_statuses=accepted_statuses,
            assertions=assertions,
            keep_failed_answer=keep_failed_answer,
            http_method=http_method_enum,
            verify_ssl=verify_ssl,
            resend_notification_after=resend_after,
            latency_warn_ms=_milliseconds(latency_warn_ms),
            latency_fail_ms=_milliseconds(latency_fail_ms),
            retry_attempts=retries,
            retry_interval_seconds=retry_interval,
        )
        bulk_requests.append(req)

    return bulk_requests
