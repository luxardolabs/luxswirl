"""What a clone of a check is made with: its source's settings, with the changes asked."""

from pydantic import ValidationError

from app.core.check_config import (
    UNSET_RUNS_AS,
    clone_overrides,
    cloned_assertions,
    cloned_request,
    cloned_script,
    cloned_statuses,
)
from app.core.check_placement import copied_selector
from app.core.exceptions import ValidationException, validation_message
from app.models.check_model import Check
from app.models.enum_model import AssignmentMode
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core._check_endpoints import clone_endpoint
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.check")


def clone_data(
    source: Check,
    overrides: CheckCreate | CheckUpdate | None,
) -> CheckCreate:
    """The clone's create payload: the source check, with the caller's overrides.

    Only the fields the caller actually SET override the source; a schema
    default the caller never sent (timeout_seconds=10, enabled=True, ...)
    must not silently replace the source's value. A null clears an optional one.

    Raises:
        ValidationException: The source holds a value no check takes now (one stored
            before its limit) that `overrides` does not replace; it names the field.
    """
    override_fields = clone_overrides(overrides)

    # Debug logging for script_code
    source_script_len = len(source.script_code) if source.script_code else 0
    override_script = getattr(overrides, "script_code", None) if overrides else None
    override_script_len = len(override_script) if override_script else 0
    logger.info(
        "Clone script_code sizes",
        extra={
            "source_script_len": source_script_len,
            "override_script_len": override_script_len,
        },
    )

    # A clone is made with a timeout: for a source with none, what an agent runs such
    # a check at, so the copy runs as the original does. A null in `overrides` is not
    # among `override_fields` (`clone_overrides`): it keeps the source's.
    timeout_seconds = override_fields.get("timeout_seconds", source.timeout_seconds)
    if timeout_seconds is None:
        timeout_seconds = int(UNSET_RUNS_AS["timeout_seconds"])

    target, port = clone_endpoint(source, override_fields)
    mode = override_fields.get("assignment_mode", source.assignment_mode)
    # A manual check's selector places it nowhere: its clone is made without it.
    placed = mode not in (None, AssignmentMode.MANUAL)
    kept_selector = copied_selector(source.agent_selector) if placed else None
    try:
        return CheckCreate(
            display_name=override_fields.get("display_name", source.display_name),
            check_type=override_fields.get("check_type", source.check_type),
            target=target,
            description=override_fields.get("description", source.description),
            interval_seconds=override_fields.get(
                "interval_seconds", source.interval_seconds
            ),
            timeout_seconds=timeout_seconds,
            **cloned_statuses(source, override_fields),
            assertions=cloned_assertions(source, override_fields),
            keep_failed_answer=override_fields.get(
                "keep_failed_answer", source.keep_failed_answer
            ),
            tls=override_fields.get("tls", source.tls),
            **cloned_request(source, override_fields),
            enabled=override_fields.get("enabled", source.enabled),
            # HTTP/JSON check fields
            http_method=override_fields.get("http_method", source.http_method),
            verify_ssl=override_fields.get("verify_ssl", source.verify_ssl),
            json_path=override_fields.get("json_path", source.json_path),
            expected_value=override_fields.get("expected_value", source.expected_value),
            # DNS check fields
            record_type=override_fields.get("record_type", source.record_type),
            nameserver=override_fields.get("nameserver", source.nameserver),
            port=port,
            expect_value=override_fields.get("expect_value", source.expect_value),
            # MySQL/Postgres check fields
            connection_string=override_fields.get(
                "connection_string", source.connection_string
            ),
            query=override_fields.get("query", source.query),
            # Common fields
            # None stored, or cleared, is none run.
            retry_attempts=override_fields.get("retry_attempts", source.retry_attempts)
            or 0,
            retry_interval_seconds=override_fields.get(
                "retry_interval_seconds", source.retry_interval_seconds
            ),
            resend_notification_after=override_fields.get(
                "resend_notification_after", source.resend_notification_after
            ),
            latency_warn_ms=override_fields.get(
                "latency_warn_ms", source.latency_warn_ms
            ),
            latency_fail_ms=override_fields.get(
                "latency_fail_ms", source.latency_fail_ms
            ),
            tags=override_fields.get("tags", source.tags),
            assignment_mode=mode,
            agent_selector=override_fields.get("agent_selector", kept_selector),
            **cloned_script(source, override_fields),
            depends_on_check_id=override_fields.get(
                "depends_on_check_id", source.depends_on_check_id
            ),
        )
    except ValidationError as e:
        raise ValidationException(validation_message(e)) from None
