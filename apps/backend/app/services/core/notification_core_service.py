"""
Notification service - business logic for notification provider operations.
"""

import asyncio
import errno
import os
import ssl
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from http import HTTPStatus
from typing import Any
from uuid import UUID

import aiosmtplib
import httpx
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_target_validator import (
    CheckTargetBlockedError,
    validate_check_target,
)
from app.core.datetime_utils import utc_now
from app.core.exceptions import NotFoundException, ValidationException
from app.core.http_header import HeaderRefusedError
from app.core.job_output import output_to_send
from app.core.target_origin import masked_error, target_origin, without_target
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.crud.notification_provider_crud import NotificationProviderCRUD
from app.db import worker_session
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import (
    CheckType,
    NotificationProviderType,
    NotificationStatus,
)
from app.models.notification_log_model import NotificationLog
from app.models.notification_provider_model import NotificationProvider
from app.notifications.config_fields import ConfigFieldError, read_config
from app.notifications.providers.base import (
    BaseNotificationProvider,
    NotificationContext,
)
from app.notifications.providers.email import (
    EmailNotificationProvider,
    RecipientsRefusedError,
)
from app.notifications.ready_mail import ReadyMail
from app.notifications.registry import NotificationRegistry
from app.schemas.notification_delivery_schema import DeliveryOutcome
from app.schemas.notification_provider_schema import (
    MAX_RATE_LIMIT_WINDOW_MINUTES,
    NotificationProviderCreate,
    NotificationProviderInDB,
    NotificationProviderUpdate,
)
from app.schemas.setting_schema import NetworkProtection
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.credential_mask import mask_credentials, mask_url_paths
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.notification")

_CONTEXT = TypeAdapter(NotificationContext)

# How long a test send may take: someone is waiting on it, and a proxy in front of
# the server gives up on a request that takes much longer.
TEST_SEND_TIMEOUT_SECONDS = 25.0


def notification_payload(context: NotificationContext) -> dict[str, Any]:
    """A notification as `notification_logs.payload` stores it (JSON)."""
    payload: dict[str, Any] = _CONTEXT.dump_python(context, mode="json")
    return payload


def notification_from_payload(payload: dict[str, Any]) -> NotificationContext:
    """The notification a `notification_logs.payload` holds."""
    return _CONTEXT.validate_python(payload)


def kept_payload(context: NotificationContext) -> dict[str, Any]:
    """A notification as its row keeps it once its delivery ended, for the log to say
    what it said: every address in it cut to its host, since a path can be a token no
    credential pattern names and the row is kept, unencrypted, for as long as the log."""
    origin = target_origin(context.target)

    def without_paths(text: str | None) -> str | None:
        if text and context.target:
            text = without_target(text, context.target)
        return mask_url_paths(text)

    return notification_payload(
        replace(
            context,
            target=origin,
            error_message=without_paths(context.error_message),
            detail=without_paths(context.detail),
            viewer_error=without_paths(context.viewer_error),
            job_output=output_to_send(context.job_output),
            alert_description=mask_url_paths(context.alert_description),
            custom_subject=mask_url_paths(context.custom_subject),
            custom_message=mask_url_paths(context.custom_message),
        )
    )


def check_notification(check: Check, result: CheckResult) -> NotificationContext:
    """What a notification says of a check and its `result`, before any alert's own
    words. What the agent wrote is masked as the target is: an error can quote the
    target, its credentials included."""
    agent = result.agent
    return NotificationContext(
        check_name=check.display_name,
        check_type=check.check_type,
        target=mask_credentials(check.target),
        agent_id=agent.id if agent else None,
        agent_name=(agent.agent_name or agent.hostname) if agent else None,
        status="success" if result.success else "error",
        success=result.success,
        latency_ms=result.latency_ms,
        timestamp=result.timestamp.isoformat(),
        error_message=mask_credentials(result.error),
        error_type=result.error_type,
        http_status_code=result.http_status_code,
        viewer_error=masked_error(
            result.error,
            result.metrics,
            ran_synthetic=check.ran_synthetic,
            configured=(check.target, check.nameserver),
            error_kind=result.error_kind,
        ),
        job_output=(
            output_to_send(result.response_data)
            if check.check_type == CheckType.HEARTBEAT and not result.success
            else None
        ),
    )


# The failures the app names itself, in words that quote nothing sent or received,
# and that another attempt would repeat.
_REFUSALS = (
    CheckTargetBlockedError,
    HeaderRefusedError,
    ConfigFieldError,
    RecipientsRefusedError,
)

# The standard phrase per status: the endpoint's own reason text is its to
# choose, and can quote the request.
_HTTP_PHRASES = {status.value: status.phrase for status in HTTPStatus}


def _chain(error: BaseException) -> list[BaseException]:
    """`error` and every exception it was raised from or during, outermost
    first, a group's members included. A library that re-raises `from None`
    still leaves the original as the context, and only types and error
    numbers are read from it."""
    chain: list[BaseException] = []
    pending = [error]
    while pending:
        current = pending.pop(0)
        if any(current is seen for seen in chain):
            continue
        chain.append(current)
        linked = (current.__cause__, current.__context__)
        pending.extend(e for e in linked if e is not None)
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
    return chain


def _os_error(chain: list[BaseException]) -> OSError | None:
    """The first operating-system error in `chain` with a known error number
    (an SSL error's number is the TLS library's, not the system's)."""
    for error in chain:
        if (
            isinstance(error, OSError)
            and not isinstance(error, ssl.SSLError)
            and error.errno in errno.errorcode
        ):
            return error
    return None


class NotificationCoreService:
    """Service for notification provider operations."""

    @staticmethod
    @spanned(ids=("provider_id",))
    async def get_provider(
        db: AsyncSession,
        provider_id: UUID,
        include_deleted: bool = False,
    ) -> NotificationProviderInDB:
        """The provider as the web seam holds it — a DTO, not the ORM row.

        Unmasked on purpose: the edit form re-renders the saved secret so an
        operator can save without retyping it.
        """
        provider = await NotificationCoreService.get_provider_by_id(
            db, provider_id, include_deleted
        )
        return NotificationProviderInDB.model_validate(provider)

    @staticmethod
    @spanned()
    async def existing_provider_ids(
        db: AsyncSession, provider_ids: list[UUID]
    ) -> set[UUID]:
        """Which of `provider_ids` are live (not deleted) providers."""
        return set(await NotificationProviderCRUD.get_by_ids(db, provider_ids))

    @staticmethod
    @spanned(ids=("provider_id",))
    async def get_provider_by_id(
        db: AsyncSession,
        provider_id: UUID,
        include_deleted: bool = False,
    ) -> NotificationProvider:
        """
        Get notification provider by ID.

        Args:
            db: Database session
            provider_id: Provider database ID
            include_deleted: Whether to include soft-deleted providers

        Returns:
            NotificationProvider instance

        Raises:
            NotFoundException: If provider not found
        """
        provider = await NotificationProviderCRUD.get_by_id(
            db, provider_id, include_deleted=include_deleted
        )

        if not provider:
            raise NotFoundException(f"Notification provider {provider_id} not found")

        return provider

    @staticmethod
    @spanned()
    async def list_providers(
        db: AsyncSession,
        skip: int = 0,
        limit: int = 100,
        provider_type: str | None = None,
        include_deleted: bool = False,
    ) -> tuple[list[NotificationProviderInDB], int]:
        """
        List notification providers with pagination.

        Args:
            db: Database session
            skip: Number of records to skip
            limit: Maximum number of records to return
            provider_type: Filter by provider type
            include_deleted: Whether to include soft-deleted providers

        Returns:
            Tuple of (providers list, total count)
        """
        providers, total = await NotificationProviderCRUD.list_paginated(
            db,
            skip=skip,
            limit=limit,
            provider_type=provider_type,
            include_deleted=include_deleted,
        )
        return [NotificationProviderInDB.model_validate(p) for p in providers], total

    @staticmethod
    @spanned()
    async def _validate_config(
        db: AsyncSession, provider_type: str | None, config: dict[str, Any]
    ) -> dict[str, Any]:
        """Hold a provider's configuration to its type's rules and its URLs to the SSRF
        settings, as a send would: the cloud-metadata range always, private networks
        when `security.block_private_networks` is on. The lookups run in a thread.

        Returns:
            The configuration to store, each field as its type.

        Raises:
            ValidationException: The type is unknown or the configuration is refused.
        """
        provider_class = (
            NotificationRegistry.get(provider_type) if provider_type else None
        )
        if provider_class is None:
            raise ValidationException(f"Unknown provider type: {provider_type}")
        network = await SettingsCoreService.get_network_protection(db)
        try:
            instance = provider_class(config, network)
            for url in instance.network_targets():
                await asyncio.to_thread(
                    validate_check_target,
                    url,
                    block_cloud_metadata=True,
                    block_private_networks=network.block_private_networks,
                )
        except Exception as e:
            record_exception_in_span(e)
            raise ValidationException(
                f"Invalid provider configuration: {str(e)}"
            ) from e
        return instance.config

    @staticmethod
    @spanned()
    async def create_provider(
        db: AsyncSession,
        data: NotificationProviderCreate,
    ) -> NotificationProviderInDB:
        """
        Create a new notification provider.

        Args:
            db: Database session
            data: Provider creation data

        Returns:
            Created provider

        Raises:
            ValidationException: If provider type is invalid or config is invalid
        """
        # Validate provider type is registered
        if not NotificationRegistry.is_registered(data.provider_type):
            available = ", ".join(NotificationRegistry.get_provider_types())
            raise ValidationException(
                f"Invalid provider type: {data.provider_type}. Available: {available}"
            )

        config = await NotificationCoreService._validate_config(
            db, data.provider_type, data.config
        )

        # Create database record
        provider = NotificationProvider(
            provider_type=data.provider_type,
            friendly_name=data.friendly_name,
            config=config,
            is_enabled=data.is_enabled,
            is_default_enabled=data.is_default_enabled,
            rate_limit_count=data.rate_limit_count,
            rate_limit_window_minutes=data.rate_limit_window_minutes,
        )

        provider = await NotificationProviderCRUD.add_provider(db, provider)

        logger.info(
            "Created notification provider",
            extra={
                "provider_friendly_name": provider.friendly_name,
                "provider_type": provider.provider_type,
                "provider_id": str(provider.id),
            },
        )

        return NotificationProviderInDB.model_validate(provider)

    @staticmethod
    @spanned(ids=("provider_id",))
    async def update_provider(
        db: AsyncSession,
        provider_id: UUID,
        data: NotificationProviderUpdate,
    ) -> NotificationProviderInDB:
        """
        Update a notification provider.

        Args:
            db: Database session
            provider_id: Provider ID
            data: Update data

        Returns:
            Updated provider

        Raises:
            NotFoundException: If provider not found
            ValidationException: If config is invalid, or a rate limit it sets
                would have no window
        """
        provider = await NotificationCoreService.get_provider_by_id(db, provider_id)

        # Judged on the row as it will be, and only when this update sets either.
        sent = data.model_fields_set
        count = data if "rate_limit_count" in sent else provider
        window = data if "rate_limit_window_minutes" in sent else provider
        if (
            (count is data or window is data)
            and count.rate_limit_count is not None
            and window.rate_limit_window_minutes is None
        ):
            raise ValidationException(
                "rate_limit_window_minutes is required with rate_limit_count: a "
                "limit with no window limits nothing"
            )

        # Update fields
        if data.friendly_name is not None:
            provider.friendly_name = data.friendly_name

        if data.config is not None:
            provider.config = await NotificationCoreService._validate_config(
                db, provider.provider_type, data.config
            )

        if data.is_enabled is not None:
            provider.is_enabled = data.is_enabled

        if data.is_default_enabled is not None:
            provider.is_default_enabled = data.is_default_enabled

        # A rate limit sent as null is removed; one left out is unchanged.
        if "rate_limit_count" in data.model_fields_set:
            provider.rate_limit_count = data.rate_limit_count

        if "rate_limit_window_minutes" in data.model_fields_set:
            provider.rate_limit_window_minutes = data.rate_limit_window_minutes

        provider = await NotificationProviderCRUD.save_provider(db, provider)

        logger.info(
            "Updated notification provider",
            extra={"provider_id": str(provider.id)},
        )

        return NotificationProviderInDB.model_validate(provider)

    @staticmethod
    @spanned(ids=("provider_id",))
    async def delete_provider(
        db: AsyncSession,
        provider_id: UUID,
        hard_delete: bool = False,
    ) -> None:
        """
        Delete a notification provider (soft delete by default).

        Args:
            db: Database session
            provider_id: Provider ID
            hard_delete: If True, permanently delete; if False, soft delete

        Raises:
            NotFoundException: If provider not found
        """
        provider = await NotificationCoreService.get_provider_by_id(db, provider_id)

        if hard_delete:
            await NotificationProviderCRUD.hard_delete_provider(db, provider)
        else:
            provider.soft_delete()

        logger.info(
            "Deleted notification provider",
            extra={
                "provider_id": str(provider_id),
                "delete_kind": "hard" if hard_delete else "soft",
            },
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def _checks_own_news(db: AsyncSession, check_id: UUID) -> NotificationContext:
        """What a notification about the check's latest result says.

        Raises:
            NotFoundException: If there is no such check
            ValidationException: If it has no result yet
        """
        check = await CheckCRUD.get_by_id(db, check_id)
        if check is None:
            raise NotFoundException(f"Check {check_id} not found")
        result = await CheckResultCRUD.get_latest_result_for_check(db, check_id)
        if result is None:
            raise ValidationException(
                f"Check {check.display_name} has no result yet to send"
            )
        return check_notification(check, result)

    @staticmethod
    @spanned(ids=("check_id", "provider_id"))
    async def test_provider(
        provider_id: UUID,
        test_message: str | None = None,
        *,
        check_id: UUID | None = None,
    ) -> tuple[bool, str | None]:
        """
        Send a test notification through a provider: made-up news, or, with
        `check_id`, that check's latest result. Each says that it is a test.

        What it sends is read in a session of its own, closed before the send, so
        an endpoint that never answers holds no database connection. A caller
        holds none either: it has run no statement in a session still open.

        Args:
            provider_id: Provider ID
            test_message: Custom test message
            check_id: The check whose latest result to send

        Returns:
            Tuple of (success, error_message)

        Raises:
            NotFoundException: If provider or check not found
            ValidationException: If the check has no result yet
        """
        news = NotificationContext(
            check_name="Test Check",
            check_type="test",
            target="test.example.com",
            agent_id=None,
            agent_name="Test Agent",
            status="success",
            success=True,
            latency_ms=123.45,
            timestamp=utc_now().isoformat(),
        )
        async with worker_session() as db:
            provider = await NotificationCoreService.get_provider_by_id(db, provider_id)
            network = await SettingsCoreService.get_network_protection(db)
            if check_id is not None:
                news = await NotificationCoreService._checks_own_news(db, check_id)
        if provider.provider_type is None:
            return False, "Unknown notification provider type"

        context = replace(
            news,
            alert_name="Test Alert",
            alert_description="This is a test notification",
            custom_message=test_message,
            is_test=True,
        )

        sent, error = await NotificationCoreService._send_test(
            provider, context, network
        )
        try:
            async with worker_session() as db:
                await NotificationProviderCRUD.note_test(
                    db, provider_id, utc_now(), error
                )
        # swallowed-exceptions: the test was sent, or not, whether or not that could be
        # kept: whoever asked is told which.
        except Exception as exc:
            record_exception_in_span(exc)
            logger.exception(
                "Test send not recorded", extra={"provider_id": str(provider_id)}
            )
        return sent, error

    @staticmethod
    @spanned()
    async def _send_test(
        provider: NotificationProvider,
        context: NotificationContext,
        network: NetworkProtection,
    ) -> tuple[bool, str | None]:
        """Send a test, with no session open: whether it went, and why not."""
        provider_id = provider.id
        if provider.provider_type is None:
            return False, "Unknown notification provider type"
        try:
            # Create provider instance and send
            provider_instance = NotificationRegistry.create_provider(
                provider.provider_type,
                provider.config,
                network,
            )
            async with asyncio.timeout(TEST_SEND_TIMEOUT_SECONDS):
                success = await provider_instance.send(context)

            if success:
                logger.info(
                    "Test notification sent successfully",
                    extra={"provider_id": str(provider_id)},
                )
                return True, None
            else:
                logger.warning(
                    "Test notification failed",
                    extra={"provider_id": str(provider_id)},
                )
                return False, "Provider returned failure status"

        except Exception as e:
            record_exception_in_span(e)
            # The summary, not the traceback: the error's text can quote what was sent.
            error_msg = NotificationCoreService._delivery_error(e)
            logger.warning(
                "Test notification error",
                extra={"provider_id": str(provider_id), "error_message": error_msg},
            )
            return False, error_msg

    @staticmethod
    @spanned(ids=("agent_id", "check_id", "alert_id"))
    async def queue_notifications(
        db: AsyncSession,
        provider_ids: Sequence[UUID],
        context: NotificationContext,
        *,
        alert_id: UUID,
        check_result_id: UUID | None,
        check_result_timestamp: datetime | None,
        check_id: UUID | None = None,
        agent_id: UUID | None = None,
        platform_problem_id: UUID | None = None,
        notification_hash: str | None = None,
        told: Mapping[UUID, int] | None = None,
    ) -> list[NotificationLog]:
        """Queue a decided notification for delivery through several providers.

        Writes one `pending` row per provider in the caller's transaction,
        with the notification in its `payload`; nothing is sent here. The
        delivery worker (`NotificationDeliveryCoreService`) claims each row
        once the transaction commits, delivers it outside any transaction and
        records the outcome, so the decision never waits on a provider.

        Args:
            db: Database session
            provider_ids: The providers to send through
            context: Notification context
            alert_id: Alert that triggered this notification
            check_result_id: Check result ID that triggered this (None when
                missing data triggered it: no_data, agent_offline)
            check_result_timestamp: Check result timestamp (None with it)
            check_id: The check the notification is about
            agent_id: The agent an agent_offline notification is about
            platform_problem_id: The problem of LuxSwirl's own it is about
            notification_hash: The alert's state key, stored on each row so
                dedup can detect transitions.
            told: How often each provider was told of the current state before
                (`SendDecision`): past 0, this is its reminder of that number.

        Returns:
            One NotificationLog row per provider, in `provider_ids` order.
        """
        now = utc_now()
        payload = notification_payload(context)
        rows: list[NotificationLog] = []
        for provider_id in provider_ids:
            times_told = (told or {}).get(provider_id, 0)
            rows.append(
                await NotificationLogCRUD.add_log(
                    db,
                    NotificationLog(
                        alert_id=alert_id,
                        notification_provider_id=provider_id,
                        check_result_id=check_result_id,
                        check_result_timestamp=check_result_timestamp,
                        check_id=check_id,
                        agent_id=agent_id,
                        platform_problem_id=platform_problem_id,
                        check_success=context.success,
                        check_latency_ms=context.latency_ms,
                        status=NotificationStatus.PENDING,
                        notification_hash=notification_hash,
                        is_resend=bool(times_told),
                        resend_count=times_told,
                        sent_at=now,
                        payload=payload,
                        next_attempt_at=now,
                    ),
                )
            )
        return rows

    @staticmethod
    def _delivery_error(error: Exception) -> str:
        """A failed delivery's error as it is stored, logged and shown.

        Built from typed fields alone, never from an error's text: that text
        quotes what was sent or received (the request URL, whose path or query
        can be the endpoint's credential, a header value, an SMTP AUTH line a
        server echoed back) and any user may read the notification log. The
        refusals the app writes keep their text (`_REFUSALS`): the SSRF refusal
        (`check_target_validator`), which names only the resolved address and
        the blocked range, a header HTTP cannot send (`http_header`), which
        names only a valid header name, a config field that cannot be read,
        which names only the field, and the recipients a mail server refused,
        told by their number and its code.
        """
        if isinstance(error, httpx.HTTPStatusError):
            code = error.response.status_code
            phrase = _HTTP_PHRASES.get(code)
            return f"HTTP {code} {phrase}" if phrase else f"HTTP {code}"
        if isinstance(error, _REFUSALS):
            return f"{type(error).__name__}: {error}"
        summary = type(error).__name__
        if isinstance(error, aiosmtplib.SMTPResponseException) and error.code > 0:
            summary += f" (SMTP {error.code})"
        chain = _chain(error)
        os_error = _os_error(chain)
        root = os_error or chain[-1]
        if type(root).__name__ != type(error).__name__:
            summary += f" ({type(root).__name__})"
        if os_error is not None and os_error.errno is not None:
            summary += f": {os.strerror(os_error.errno)}"
        return summary

    @staticmethod
    @spanned(ids=("provider_id",))
    async def deliver(
        provider_type: str,
        provider_id: UUID,
        config: dict[str, Any],
        context: NotificationContext,
        network: NetworkProtection,
        *,
        timeout_seconds: float,
    ) -> DeliveryOutcome:
        """One attempt to deliver a notification (`_attempt`)."""
        return await NotificationCoreService._attempt(
            provider_type,
            provider_id,
            config,
            network,
            lambda provider: provider.send(context),
            timeout_seconds=timeout_seconds,
        )

    @staticmethod
    @spanned(ids=("provider_id",))
    async def deliver_mail(
        provider_id: UUID,
        config: dict[str, Any],
        mail: ReadyMail,
        network: NetworkProtection,
        *,
        timeout_seconds: float,
    ) -> DeliveryOutcome:
        """One attempt to deliver a mail written already, through an email provider, by
        the rules of a notification's (`_attempt`)."""

        async def send(provider: BaseNotificationProvider) -> bool:
            if not isinstance(provider, EmailNotificationProvider):
                raise ConfigFieldError("Only an email provider sends a mail")
            return await provider.send_ready(mail)

        return await NotificationCoreService._attempt(
            NotificationProviderType.EMAIL,
            provider_id,
            config,
            network,
            send,
            timeout_seconds=timeout_seconds,
        )

    @staticmethod
    @spanned(ids=("provider_id",))
    async def _attempt(
        provider_type: str,
        provider_id: UUID,
        config: dict[str, Any],
        network: NetworkProtection,
        send: Callable[[BaseNotificationProvider], Awaitable[bool]],
        *,
        timeout_seconds: float,
    ) -> DeliveryOutcome:
        """One delivery attempt through a provider under the SSRF settings
        `network`, cut off after `timeout_seconds`: its outcome, never raised.

        A refusal the provider's settings make certain to repeat (the SSRF
        refusal, a header HTTP cannot send, a field that cannot be read, an
        HTTP 4xx other than 408 and 429) is not worth another attempt, nor is
        one whose mail server refused some of the recipients, since the others
        have it; any other failure may be.
        """
        provider_instance: BaseNotificationProvider | None = None
        try:
            provider_instance = NotificationRegistry.create_provider(
                provider_type, config, network
            )
            async with asyncio.timeout(timeout_seconds):
                delivered = await send(provider_instance)
            if delivered:
                return DeliveryOutcome(
                    status=NotificationStatus.SENT, error=None, retryable=False
                )
            return DeliveryOutcome(
                status=NotificationStatus.FAILED,
                error="Provider returned failure",
                retryable=True,
            )
        except Exception as e:
            record_exception_in_span(e)
            # The summary, not the traceback: the error's text can quote what was sent.
            error_msg = NotificationCoreService._delivery_error(e)
            logger.warning(
                "Notification send failed",
                extra={"provider_id": str(provider_id), "error_message": error_msg},
            )
            return DeliveryOutcome(
                status=NotificationStatus.FAILED,
                error=error_msg,
                retryable=NotificationCoreService._worth_retrying(e),
                reached=provider_instance is not None
                and provider_instance.may_have_arrived(),
            )

    @staticmethod
    def _worth_retrying(error: Exception) -> bool:
        """Whether a failed attempt may succeed when tried again."""
        if isinstance(error, _REFUSALS):
            return False
        if isinstance(error, httpx.HTTPStatusError):
            code = error.response.status_code
            return code >= 500 or code in (408, 429)
        return True

    @staticmethod
    @spanned()
    async def check_rate_limit(
        db: AsyncSession,
        provider: NotificationProvider,
        *,
        now: datetime,
        log_id: UUID,
    ) -> tuple[bool, str | None]:
        """Whether delivering the notification row `log_id` now would exceed
        its provider's rate limit.

        What was sent in the window counts, by when it was delivered, so a
        backlog decided before the window is still held to the limit; what the
        limit held back does not, or a provider asked for more than its limit
        would never send again. Those
        in flight elsewhere count too, but never the row itself, which a
        stopped worker can leave `sending` before it is claimed again.

        Args:
            db: Database session
            provider: Notification provider
            now: The instant the delivery is judged at
            log_id: The row being judged

        Returns:
            Tuple of (is_limited, reason)
        """
        if not provider.rate_limit_count or not provider.rate_limit_window_minutes:
            return False, None

        # One stored before the window was bounded can be past what a date holds.
        window_minutes = min(
            provider.rate_limit_window_minutes, MAX_RATE_LIMIT_WINDOW_MINUTES
        )
        window_start = now - timedelta(minutes=window_minutes)

        count = await NotificationLogCRUD.count_delivered_for_provider_since(
            db, provider.id, window_start, now=now, excluding=log_id
        )

        if count >= provider.rate_limit_count:
            return True, (
                f"Rate limit exceeded: {count}/{provider.rate_limit_count} "
                f"notifications in {window_minutes} minutes"
            )

        return False, None

    @staticmethod
    def readable_config(
        schema: dict[str, dict[str, Any]], config: dict[str, Any]
    ) -> dict[str, Any]:
        """A stored provider's config as a send reads it, field by field, without
        the ones that cannot be read."""
        shown: dict[str, Any] = {}
        for name, value in config.items():
            try:
                shown |= read_config(schema, {name: value}, stored=True)
            except ConfigFieldError as e:
                logger.warning(
                    "Stored provider setting not usable, left out of its form",
                    extra={"field": name, "error": e},
                )
        return shown

    @staticmethod
    def get_available_provider_types() -> list[dict[str, Any]]:
        """
        Get list of available provider types with their schemas.

        Returns:
            List of provider information dictionaries
        """
        return NotificationRegistry.get_provider_info()
