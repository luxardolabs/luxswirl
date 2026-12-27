"""
Alert evaluation - decides, per incoming check result, whether an alert fires
and whether its notification is sent, resent, de-duplicated or suppressed.

The configuration side of alerts (CRUD, check assignment, snoozing) lives in
`alert_core_service`. This is the engine the alert decision worker drives
(`AlertDecisionCoreService.decide_check`), one check's queued results at a
time, oldest first: it reads the configured alerts and writes each decision to
the notification log (`notification_logs`), a notification to send as a
`pending` row that the delivery worker delivers once the decision commits
(`NotificationDeliveryCoreService`). Nothing here waits on a provider.
"""

import hashlib
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.alert_state import (
    AGENT_OFFLINE,
    CERTIFICATE_SAFE,
    CERTIFICATE_WARNED,
    CHECK_SILENT,
    OUTAGE_STATES,
    PARENT_DOWN,
    RECOVERY_NOT_ANNOUNCED,
    THRESHOLD_BREACHED,
    THRESHOLD_CLEAR,
    by_own_name,
    told_before,
)
from app.core.credential_mask import mask_credentials
from app.core.datetime_utils import utc_now
from app.crud.alert_coverage_crud import AlertCoverageCRUD
from app.crud.alert_crud import AlertCRUD
from app.crud.check_result_crud import CheckResultCRUD
from app.crud.notification_log_crud import NotificationLogCRUD
from app.models.alert_model import Alert
from app.models.check_model import Check
from app.models.check_result_model import CheckResult
from app.models.enum_model import (
    AlertNews,
    AlertTriggerType,
    CheckType,
    NotificationStatus,
)
from app.models.notification_log_model import NotificationLog
from app.notifications.news import CERTIFICATE_DETAIL
from app.notifications.providers.base import NotificationContext
from app.schemas.alert_schema import SendDecision
from app.schemas.check_outage_schema import CheckView, CutOff
from app.schemas.maintenance_cover_schema import Cover, HeldBy
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.alert_coverage_core_service import AlertCoverageCoreService
from app.services.core.alert_hold_core_service import AlertHoldCoreService
from app.services.core.alert_telling_core_service import AlertTellingCoreService
from app.services.core.check_outage_core_service import CheckOutageCoreService
from app.services.core.maintenance_hold_core_service import MaintenanceHoldCoreService
from app.services.core.notification_core_service import (
    NotificationCoreService,
    check_notification,
)
from app.shared.logger import get_logger

# notification_logs.notification_hash is String(64).
STATE_KEY_LENGTH = 64
# Why the row recording an alert switched on again was not sent.
SWITCHED_ON_AGAIN = "Alert switched on again; an outage from here on is announced"

logger = get_logger("luxswirl.services.alert")

# The triggers judged across the agents that run the check.
VIEW_TRIGGER_TYPES = frozenset(
    {
        AlertTriggerType.STATUS_CHANGE,
        AlertTriggerType.REPEATED_FAILURE,
        AlertTriggerType.THRESHOLD,
    }
)

SILENCE_TRIGGER_TYPES = frozenset(
    {AlertTriggerType.NO_DATA, AlertTriggerType.AGENT_OFFLINE}
)


class AlertEvaluationCoreService:
    """Evaluates check results against alerts and queues their notifications."""

    @staticmethod
    async def evaluate_check_result(
        db: AsyncSession,
        check_result: CheckResult,
        *,
        decided: Mapping[UUID, datetime] | None = None,
        waiting: Collection[UUID] = (),
        cut_off: CutOff | None = None,
        again: bool = False,
        cover: Cover | None = None,
        as_measured: bool = True,
        settling: frozenset[UUID] = frozenset(),
    ) -> None:
        """
        Evaluate a check result against all applicable alerts.

        This is the main entry point for alert evaluation.

        Args:
            db: Database session
            check_result: Check result to evaluate
            decided: How far each agent's results of the check are decided
                (`CheckOutageCoreService.view`)
            waiting: The agents with results that wait to be decided (the same)
            cut_off: The late results this is the first decided after
                (`_tell_end_in`)
            again: Judge the check's newest result once more, for what is due by
                the time alone (`AlertDecisionCoreService.judge_again`)
            cover: What maintenance windows cover, now and when the result was
                measured: a notification one holds is recorded as held, not sent
            as_measured: Whether a window open when it was measured holds it too
            settling: The agents whose last failure a window held, not judged since
                (`MaintenanceHoldCoreService.settling`)
        """
        # Load the check with agent
        await AlertCRUD.load_result_check_and_agent(db, check_result)
        check = check_result.check

        # The alerts mapped to the check, and the global ones that cover it.
        covering = await AlertCoverageCoreService.alerts_on_check(db, check)
        all_alerts = [alert for alert, _ in covering]

        logger.debug(
            "Evaluating alerts for check",
            extra={
                # post-db-filter: log field: every alert listed is evaluated below
                "alert_count": len(all_alerts),
                "check_name": check.display_name,
                "check_id": str(check.id),
                "status": check_result.status,
            },
        )

        # Evaluate each alert. The silence triggers fire on the absence of
        # results, so a result is not theirs to evaluate: the scheduled
        # SilenceAlertCoreService pass owns them, recoveries included.
        # Each alert in its own savepoint: one that fails (a stored trigger_config
        # of the wrong type, say) is logged and rolled back, and the next alert
        # on the check is still evaluated.
        # The check at this result, across the agents that run it: what the
        # status and threshold alerts' state, recovery and clear state are
        # judged by. Read only when such an alert is on the check.
        held, away = AlertEvaluationCoreService._in_maintenance(
            cover, check_result, as_measured=as_measured
        )
        if held is None or held.agent_id is not None:
            away |= settling - {check_result.agent_id}
        view = (
            await CheckOutageCoreService.view(
                db, check, check_result, decided, waiting, away
            )
            if any(alert.trigger_type in VIEW_TRIGGER_TYPES for alert in all_alerts)
            else CheckView.of(check_result)
        )
        for alert, held_since in covering:
            if alert.trigger_type in SILENCE_TRIGGER_TYPES:
                continue
            if not again and await AlertEvaluationCoreService._already_judged(
                db, alert, check, check_result
            ):
                continue
            # swallowed-exceptions: one alert's failure is logged with its id and rolled back in its savepoint; the other alerts on the check must still fire
            try:
                async with db.begin_nested():
                    if cut_off is not None:
                        await AlertEvaluationCoreService._tell_end_in(
                            db,
                            alert,
                            check,
                            check_result,
                            cut_off,
                            view=view,
                            held=held,
                        )
                    if held_since is not None and (
                        await AlertHoldCoreService.still_held(
                            db, alert, check, check_result, view, held_since
                        )
                    ):
                        continue
                    should_fire = await AlertEvaluationCoreService._should_fire_alert(
                        db, alert, check, check_result, view=view
                    )
                    if should_fire and await AlertEvaluationCoreService._fire_alert(
                        db,
                        alert,
                        check,
                        check_result,
                        view=view,
                        decided=decided,
                        held=held,
                    ):
                        continue
                    await AlertEvaluationCoreService._note_cleared(
                        db, alert, check, check_result, view, decided, waiting
                    )
                    if cover:
                        await AlertEvaluationCoreService._note_maintenance(
                            db, alert, check, check_result, view, cover, held, decided
                        )
            except Exception:
                logger.exception(
                    "Alert evaluation failed",
                    extra={
                        "alert_id": str(alert.id),
                        "alert_name": alert.name,
                        "check_id": str(check.id),
                    },
                )

    @staticmethod
    def _in_maintenance(
        cover: Cover | None, check_result: CheckResult, *, as_measured: bool
    ) -> tuple[HeldBy | None, frozenset[UUID]]:
        """The maintenance window that holds what this result has to tell, and, when
        none covers the whole check, the other agents of it that one covers."""
        if not cover:
            return None, frozenset()
        now = utc_now()
        behind = timedelta(seconds=check_result.agent.clock_behind_seconds or 0)
        measured = min(check_result.timestamp + behind, now)
        held = cover.holds_result(
            check_result.check_id,
            check_result.agent_id,
            (now, measured) if as_measured else (now,),
        )
        if held is not None and held.agent_id is None:
            return held, frozenset()
        return held, cover.away(check_result.check_id, now) - {check_result.agent_id}

    @staticmethod
    async def _certificate_safe_everywhere(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        decided: Mapping[UUID, datetime] | None,
    ) -> bool:
        """Whether the result's certificate is outside every band, and no agent that
        runs the check last saw one that is not."""
        if not AlertEvaluationCoreService._certificate_safe(alert, check_result):
            return False
        seen = await CheckOutageCoreService.view(db, check, check_result, decided)
        return all(
            AlertEvaluationCoreService._certificate_safe(alert, result)
            for result in seen.results
            if AlertEvaluationCoreService._certificate(result)
        )

    @staticmethod
    async def _note_maintenance(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        view: CheckView,
        cover: Cover,
        held: HeldBy | None,
        decided: Mapping[UUID, datetime] | None,
    ) -> None:
        """Keep the record of what maintenance holds in step with a result that sent
        nothing: what it held is over, with nobody owed its end; or the end of an
        outage somebody was told of waits for an agent a window covers."""
        by_latency = alert.trigger_type == AlertTriggerType.THRESHOLD
        config = alert.trigger_config
        if alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY:
            over = (
                held is not None
                and await AlertEvaluationCoreService._certificate_safe_everywhere(
                    db, alert, check, check_result, decided
                )
            )
        else:
            over = view.clear(config) if by_latency else view.up
        if over:
            if held is not None:
                await MaintenanceHoldCoreService.end_for(db, alert.id, check.id)
            return
        if held is not None or not alert.notify_on_recovery:
            return
        agent_id = view.held_back(config, by_latency=by_latency)
        by = cover.holds_agent(agent_id, utc_now()) if agent_id else None
        if by is not None and await AlertEvaluationCoreService._ends_breach(
            db, alert, check
        ):
            await MaintenanceHoldCoreService.note(
                db, alert.id, by, check_result.timestamp, check_id=check.id
            )

    @staticmethod
    async def _tell_end_in(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        cut_off: CutOff,
        *,
        view: CheckView,
        held: HeldBy | None = None,
    ) -> None:
        """Tell the end, among results that came late, of an outage told before them,
        when `check_result` finds the check down: that is a new outage, told as one.
        With the check up `check_result` tells of the end itself, and an outage that
        began and ended among them is told by nobody."""
        config = alert.trigger_config
        by_latency = alert.trigger_type == AlertTriggerType.THRESHOLD
        if not (view.breached(config) if by_latency else view.down):
            return
        told = await AlertEvaluationCoreService._breach_row(db, alert, check)
        if told is None:
            return
        good = await CheckOutageCoreService.first_up_between(
            db,
            check,
            max(cut_off.since, told.check_result_timestamp or cut_off.since),
            check_result.timestamp,
            config if by_latency else None,
        )
        if good is None:
            return
        await AlertCRUD.load_result_check_and_agent(db, good)
        # The check as it was then, not as it is known to be since.
        then = await CheckOutageCoreService.view(db, check, good)
        if await AlertEvaluationCoreService._should_fire_alert(
            db, alert, check, good, view=then
        ) and await AlertEvaluationCoreService._fire_alert(
            db, alert, check, good, view=then, held=held
        ):
            return
        await AlertEvaluationCoreService._note_cleared(db, alert, check, good, then)
        if by_latency or not check_result.success:
            return
        # Another agent's result is the one that finds it down.
        failing = max(
            (result for result in view.speaking if not result.success),
            key=lambda result: result.timestamp,
        )
        await AlertCRUD.load_result_check_and_agent(db, failing)
        if await AlertEvaluationCoreService._should_fire_alert(
            db, alert, check, failing, view=view
        ):
            await AlertEvaluationCoreService._fire_alert(
                db, alert, check, failing, view=view, held=held
            )

    @staticmethod
    async def _already_judged(
        db: AsyncSession, alert: Alert, check: Check, check_result: CheckResult
    ) -> bool:
        """Whether the alert's last notification row for this check came from
        this result or a later one of the same agent.

        Such a result says nothing new: it would repeat a decision, or set the
        alert back to a state its agent has left. Another agent's stamps say
        nothing of this one's: its clock may run ahead, or this one's report be
        late.
        """
        last = await AlertCRUD.get_last_notification_for_dedup(db, alert.id, check.id)
        if last is None or last.check_result_timestamp is None:
            return False
        if check_result.timestamp > last.check_result_timestamp:
            return False
        told_of = await CheckResultCRUD.list_for_check_at(
            db, check.id, [last.check_result_timestamp]
        )
        # A result retention removed is taken as this agent's.
        return not told_of or told_of[0].agent_id == check_result.agent_id

    @staticmethod
    def _compute_alert_state_key(
        alert: Alert,
        check_result: CheckResult,
        *,
        parent_down: bool = False,
        view: CheckView | None = None,
    ) -> str:
        """The alert's state key, as `notification_logs.notification_hash` holds it.

        A key longer than the column (a threshold value of many digits stored
        before configs were validated) is its SHA-256: still one stable value
        per state, so dedup matches, and the log row can always be written.
        """
        return AlertEvaluationCoreService._fit_state_key(
            AlertEvaluationCoreService._state_key(
                alert, check_result, parent_down=parent_down, view=view
            )
        )

    @staticmethod
    def _fit_state_key(key: str) -> str:
        """`key` as the log column holds it: itself, or its SHA-256 when longer."""
        if len(key) <= STATE_KEY_LENGTH:
            return key
        return hashlib.sha256(key.encode()).hexdigest()

    @staticmethod
    def _threshold_key(*, breached: bool) -> str:
        """A threshold alert's state key: breached, or on the safe side. It names
        no value, so an edit of the threshold during a breach leaves the breach
        the alert announced, judged against the threshold as it now is."""
        return THRESHOLD_BREACHED if breached else THRESHOLD_CLEAR

    @staticmethod
    def _comparable_key(alert: Alert, stored: str | None) -> str | None:
        """A stored state key as the current keys read it. A threshold key
        stored with its comparison (`threshold:latency_ms:>:100`, `...:ok`) is
        the breach, or the safe side, it recorded; one too long for the column,
        stored as its SHA-256, is read by the alert's comparison as it stands.
        status_change and repeated_failure read each other's as their own."""
        if stored is None or stored in (THRESHOLD_BREACHED, THRESHOLD_CLEAR):
            return stored
        stored = by_own_name(alert.trigger_type, stored)
        if stored.startswith("threshold:"):
            return THRESHOLD_CLEAR if stored.endswith(":ok") else THRESHOLD_BREACHED
        if alert.trigger_type == AlertTriggerType.THRESHOLD:
            config = alert.trigger_config or {}
            comparison = (
                f"threshold:{config.get('metric', 'latency_ms')}:"
                f"{config.get('operator', '>')}:{config.get('value')}"
            )
            fit = AlertEvaluationCoreService._fit_state_key
            if stored == fit(comparison):
                return THRESHOLD_BREACHED
            if stored == fit(f"{comparison}:ok"):
                return THRESHOLD_CLEAR
        return stored

    @staticmethod
    def _breach_key(alert: Alert) -> str | None:
        """The state key of the alert's outage or breach, as the log column
        holds it; None for an alert with no such state."""
        if alert.trigger_type not in VIEW_TRIGGER_TYPES:
            return None
        return OUTAGE_STATES[alert.trigger_type]

    @staticmethod
    def _state_key(
        alert: Alert,
        check_result: CheckResult,
        *,
        parent_down: bool = False,
        view: CheckView | None = None,
    ) -> str:
        """Stable string identifying the alert's current state.

        Stored in `notification_logs.notification_hash` so `_should_send_notification`
        can detect state transitions (key changed → fire) vs steady-state (key same →
        dedup). For SSL the key carries the threshold band, so each band crossed
        is its own transition.

        Format: `<trigger_type>:<state>` for normal evaluations; `parent_down` when the
        leaf is being suppressed by a downed parent. A status or threshold
        state is the check's across the agents that run it (`view`; the result
        alone by default).
        """
        if parent_down:
            return PARENT_DOWN

        trigger_type = alert.trigger_type
        config = alert.trigger_config or {}

        if trigger_type == "status_change":
            down = view.down if view else not check_result.success
            return f"status:{'down' if down else 'up'}"

        if trigger_type == "threshold":
            return AlertEvaluationCoreService._threshold_key(
                breached=(view or CheckView.of(check_result)).breached(config),
            )

        if trigger_type == "repeated_failure":
            down = view.down if view else not check_result.success
            return f"repeated_failure:{'down' if down else 'up'}"

        if trigger_type == "ssl_cert_expiry":
            thresholds = sorted(
                config.get("days_thresholds") or [config.get("days_threshold", 30)]
            )
            days_until = AlertEvaluationCoreService._days_left(
                AlertEvaluationCoreService._certificate(check_result)
            )
            if days_until is None:
                return "ssl:unknown"
            for t in thresholds:
                if days_until <= t:
                    return f"ssl:lte:{t}"
            return CERTIFICATE_SAFE

        return f"{trigger_type}:active"

    @staticmethod
    async def _should_fire_alert(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        *,
        view: CheckView | None = None,
    ) -> bool:
        """
        Determine if an alert should fire based on trigger conditions.

        Args:
            db: Database session
            alert: Alert to evaluate
            check: Check being evaluated
            check_result: Latest check result

        Returns:
            True if alert should fire
        """
        trigger_type = alert.trigger_type
        trigger_config = alert.trigger_config

        if trigger_type == "status_change":
            return await AlertEvaluationCoreService._evaluate_status_change(
                db, alert, check, check_result, trigger_config, view=view
            )
        elif trigger_type == "threshold":
            return await AlertEvaluationCoreService._evaluate_threshold(
                db, alert, check, check_result, trigger_config, view=view
            )
        elif trigger_type == "repeated_failure":
            return await AlertEvaluationCoreService._evaluate_repeated_failure(
                db, alert, check, check_result, trigger_config, view=view
            )
        elif trigger_type == "ssl_cert_expiry":
            return await AlertEvaluationCoreService._evaluate_ssl_cert_expiry(
                db, alert, check, check_result, trigger_config
            )
        else:
            logger.warning(
                "Unknown trigger type",
                extra={"trigger_type": trigger_type},
            )
            return False

    @staticmethod
    async def _evaluate_status_change(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        config: dict[str, Any],
        *,
        view: CheckView | None = None,
    ) -> bool:
        """Evaluate status_change trigger.

        A failed result fires once its agent has failed `consecutive_failures`
        times in a row (each agent of a check several run is counted on its
        own); a heartbeat's fires at once, since its grace is what a late call is
        allowed and the next failure is a whole period away. A successful one fires a recovery when the check is up across
        its agents (`view`) and the alert's last word on the check was its
        outage. The result is judged against the results up to it: a report
        carries several results of one check, each evaluated in turn.
        """
        view = view or CheckView.of(check_result)
        on_status = config.get("on_status", ["error"])
        consecutive_failures = config.get("consecutive_failures", 1)

        current_status = "success" if check_result.success else "error"

        if current_status == "success" and alert.notify_on_recovery:
            return view.up and await AlertEvaluationCoreService._ends_breach(
                db, alert, check
            )

        if current_status not in on_status:
            return False

        if current_status == "success":
            # While another agent keeps the check down, a success tells nothing
            # of its outage.
            return view.up

        if consecutive_failures > 1 and check.check_type != CheckType.HEARTBEAT:
            recent_results = await AlertCRUD.get_recent_results_for_check(
                db,
                check.id,
                consecutive_failures,
                at_or_before=check_result.timestamp,
                agent_id=check_result.agent_id,
            )

            # post-db-filter: the read is LIMIT consecutive_failures; this asks whether that many exist
            if len(recent_results) < consecutive_failures:
                return False

            return all(not r.success for r in recent_results)

        return True

    @staticmethod
    async def _breach_row(
        db: AsyncSession, alert: Alert, check: Check
    ) -> NotificationLog | None:
        """The alert's last row for the check, a parent's outage over it aside,
        when it was the alert's outage or breach, or records that the alert was
        switched on again during one; None otherwise."""
        last = await AlertCRUD.get_last_notification_for_dedup(
            db, alert.id, check.id, skip_hashes=(PARENT_DOWN,)
        )
        breach = AlertEvaluationCoreService._breach_key(alert)
        if last is None or breach is None:
            return None
        state = AlertEvaluationCoreService._comparable_key(
            alert, last.notification_hash
        )
        return last if state in (breach, told_before(breach)) else None

    @staticmethod
    async def _ends_breach(db: AsyncSession, alert: Alert, check: Check) -> bool:
        """Whether the alert's last word on the check, a parent's outage over it
        aside, was its outage or breach, and it reached somebody or still may: a
        recovery tells of the end of an outage the alert announced,
        never of one nobody was told of."""
        breach = await AlertEvaluationCoreService._breach_row(db, alert, check)
        return breach is not None and await AlertTellingCoreService.was_told(
            db, alert, breach
        )

    @staticmethod
    # dropped-input: one of the _evaluate_* family, dispatched by trigger type on a
    # shared signature; a threshold reads its alert, the view and its history.
    async def _evaluate_threshold(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        config: dict[str, Any],
        *,
        view: CheckView | None = None,
    ) -> bool:
        """Evaluate threshold trigger: fires while a latency of the check's
        agents meets the comparison (e.g. > 1000 ms), and, when it notifies on
        recovery, once every agent's latency is back on the safe side after a
        breach it announced."""
        view = view or CheckView.of(check_result)
        if view.breached(config):
            return True
        if not alert.notify_on_recovery or not view.clear(config):
            return False
        return await AlertEvaluationCoreService._ends_breach(db, alert, check)

    @staticmethod
    async def _evaluate_repeated_failure(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        config: dict[str, Any],
        *,
        view: CheckView | None = None,
    ) -> bool:
        """Evaluate repeated_failure trigger: status_change's rules."""
        return await AlertEvaluationCoreService._evaluate_status_change(
            db, alert, check, check_result, config, view=view
        )

    @staticmethod
    def _certificate(check_result: CheckResult) -> dict[str, Any]:
        """The certificate the result's metrics describe, empty when they describe
        none: an agent chooses their shape, so nothing in them is taken as read."""
        found: Any = check_result.get_metrics()
        for key in ("response", "ssl_certificate"):
            found = found.get(key) if isinstance(found, dict) else None
        return found if isinstance(found, dict) else {}

    @staticmethod
    def _days_left(certificate: dict[str, Any]) -> int | float | None:
        """The days until the certificate expires, or None when they are no number."""
        days = certificate.get("days_until_expiration")
        if isinstance(days, bool) or not isinstance(days, int | float):
            return None
        return days

    @staticmethod
    def _ssl_warned(row: NotificationLog) -> bool:
        """Whether `row` warned of a certificate, in a band or unreadable, or
        records that the alert was switched on again after such a warning."""
        state = row.notification_hash
        return state is not None and (
            state.startswith("ssl:lte:")
            or state in ("ssl:unknown", told_before(CERTIFICATE_WARNED))
        )

    @staticmethod
    def _certificate_safe(alert: Alert, check_result: CheckResult) -> bool:
        """Whether the result's certificate is outside every band of the alert."""
        return (
            AlertEvaluationCoreService._compute_alert_state_key(alert, check_result)
            == CERTIFICATE_SAFE
        )

    @staticmethod
    async def _evaluate_ssl_cert_expiry(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        config: dict[str, Any],
    ) -> bool:
        """Evaluate ssl_cert_expiry trigger.

        Fires while a cert is within `max(days_thresholds)` days of expiry. The
        escalation between bands (e.g. 30 → 14 → 7) is driven by the state key
        computed in `_compute_alert_state_key` and the dedup logic in
        `_should_send_notification` — this method just gates "are we in any band."

        Also fires once on recovery (cert renewed past all thresholds) when the
        most recent notification for this alert+check was in-band, so operators
        see "cert was at 5 days, renewed to 90 days" instead of silence. Gated by
        `alert.notify_on_recovery` (same flag status_change uses).
        """
        # Support both single threshold (legacy) and array of thresholds
        days_thresholds = config.get("days_thresholds", [])
        if not days_thresholds:
            # Fallback to single threshold for backward compatibility
            days_thresholds = [config.get("days_threshold", 30)]

        # Get SSL cert info from check result metrics
        ssl_cert = AlertEvaluationCoreService._certificate(check_result)
        if not ssl_cert:
            # No SSL cert data - not applicable
            return False

        days_until_expiration = AlertEvaluationCoreService._days_left(ssl_cert)
        if days_until_expiration is None:
            # A certificate whose expiry cannot be read is one this alert cannot
            # watch: say so (state `ssl:unknown`, once) rather than stay silent.
            return True

        max_threshold = max(days_thresholds)
        in_danger_zone = bool(days_until_expiration <= max_threshold)

        if in_danger_zone:
            return True

        # Cert is currently safe. Fire once if the last notification we sent for
        # this alert+check was in-band (`ssl:lte:*`) or about an unreadable
        # expiry (`ssl:unknown`): the renewal, or the expiry readable again.
        # No DB hit if the alert doesn't want recovery notifications.
        if not alert.notify_on_recovery:
            return False

        last_notification = await AlertCRUD.get_last_notification_for_dedup(
            db, alert.id, check.id, skip_hashes=(PARENT_DOWN,)
        )
        return last_notification is not None and (
            AlertEvaluationCoreService._ssl_warned(last_notification)
        )

    @staticmethod
    async def _fire_alert(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        *,
        view: CheckView | None = None,
        decided: Mapping[UUID, datetime] | None = None,
        held: HeldBy | None = None,
    ) -> bool:
        """
        Fire an alert - queue its notification for each configured provider.

        One a maintenance window holds (`held`) is recorded as held instead, and
        no notification row is written: the outage stays untold.

        Args:
            db: Database session
            alert: Alert to fire
            check: Check that triggered the alert
            check_result: Check result that triggered the alert

        Returns:
            Whether a window held it
        """
        logger.info(
            "Firing alert",
            extra={
                "alert_name": alert.name,
                "alert_id": str(alert.id),
                "check_name": check.display_name,
                "check_id": str(check.id),
                "status": check_result.status,
            },
        )

        is_recovery = AlertEvaluationCoreService._is_recovery(
            alert, check_result, view=view
        )

        # Recovery notifications bypass parent suppression — operator wants to
        # know a leaf came back even while the parent is still down.
        if not is_recovery:
            parent_suppressed = (
                await AlertEvaluationCoreService._handle_parent_suppression(
                    db, alert, check, check_result
                )
            )
            if parent_suppressed:
                return False

        # De-duplication: Check if we should send this notification
        # Industry best practice - don't spam notifications for same status
        decision = await AlertEvaluationCoreService._should_send_notification(
            db, alert, check, check_result, view=view
        )

        if not decision.send:
            logger.debug(
                "Skipping notification - de-duplicated (same status recently notified)",
                extra={"alert_name": alert.name, "alert_id": str(alert.id)},
            )
            return False

        if held is not None:
            await MaintenanceHoldCoreService.note(
                db, alert.id, held, check_result.timestamp, check_id=check.id
            )
            return True

        # A latency breach tells of the result that breaches it most, which
        # may be another agent's than the result that fired it.
        subject = check_result
        if alert.trigger_type == AlertTriggerType.THRESHOLD:
            # A breach tells of the latency that breaches it most, a recovery
            # of the newest one back on the safe side: either may be another
            # agent's than the result judged (a timeout has no latency).
            judged = view or CheckView.of(check_result)
            subject = (
                judged.newest_clear(alert.trigger_config)
                if is_recovery
                else judged.worst(alert.trigger_config)
            ) or check_result
            if subject is not check_result:
                await AlertCRUD.load_result_check_and_agent(db, subject)
        told_by = view or CheckView.of(check_result)
        if is_recovery and alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY:
            told_by = await CheckOutageCoreService.view(
                db, check, check_result, decided, away=told_by.away
            )
        context = AlertEvaluationCoreService._build_notification_context(
            alert,
            check,
            subject,
            is_recovery=is_recovery,
            reporting=await CheckOutageCoreService.reporting(
                db, check, check_result, told_by
            ),
        )
        # State key recorded on every NotificationLog row so dedup can detect
        # transitions. Computed once per fire.
        await AlertEvaluationCoreService.queue_for_providers(
            db,
            alert.id,
            context,
            decision,
            state_key=AlertEvaluationCoreService._compute_alert_state_key(
                alert, check_result, view=view
            ),
            check_id=check.id,
            check_result_id=check_result.id,
            check_result_timestamp=check_result.timestamp,
        )
        return False

    @staticmethod
    def _is_recovery(
        alert: Alert, check_result: CheckResult, *, view: CheckView | None = None
    ) -> bool:
        """Whether this fire tells of a recovery.

        For an SSL expiry alert, only a certificate back out of every band
        (state `ssl:ok`): the check succeeds while a certificate expires, so
        its success says nothing. For the others, a successful check.
        """
        if not alert.notify_on_recovery:
            return False
        if alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY:
            return AlertEvaluationCoreService._certificate_safe(alert, check_result)
        if alert.trigger_type == AlertTriggerType.THRESHOLD:
            # The check succeeds while its latency breaches: only the latency
            # back on the safe side is a recovery.
            return (view or CheckView.of(check_result)).clear(alert.trigger_config)
        return bool(check_result.success)

    @staticmethod
    def _ssl_detail(check_result: CheckResult) -> str | None:
        """What an SSL expiry alert found, in one line, or None without a cert."""
        cert = AlertEvaluationCoreService._certificate(check_result)
        if not cert:
            return None
        days = AlertEvaluationCoreService._days_left(cert)
        if days is None:
            return (
                f"{CERTIFICATE_DETAIL}expiry could not be read "
                f"(reported as {cert.get('expiration_date')!r})"
            )
        if days < 0:
            return f"{CERTIFICATE_DETAIL}expired {-days} day{'s' if days != -1 else ''} ago"
        if days == 0:
            return f"{CERTIFICATE_DETAIL}expires today"
        return f"{CERTIFICATE_DETAIL}expires in {days} day{'s' if days != 1 else ''}"

    @staticmethod
    def _news(
        alert: Alert,
        check_result: CheckResult,
        *,
        is_recovery: bool,
        reporting: Collection[CheckResult] = (),
    ) -> AlertNews | None:
        """What the alert found, when that is not the check's status. A check that
        an agent finds down (`reporting`, the latest result of each that reports; the
        result told of by default) is down whatever its latency. A certificate is
        OK only when every one of them saw a safe one."""
        latest = reporting or (check_result,)
        if alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY:
            renewed = is_recovery and all(
                AlertEvaluationCoreService._certificate_safe(alert, result)
                for result in latest
            )
            return AlertNews.CERTIFICATE_OK if renewed else AlertNews.CERTIFICATE
        if alert.trigger_type != AlertTriggerType.THRESHOLD:
            return None
        if not all(result.success for result in latest):
            return AlertNews.DOWN
        if is_recovery:
            return AlertNews.LATENCY_OK
        over = (alert.trigger_config or {}).get("operator", ">") in (">", ">=")
        return AlertNews.SLOW if over else AlertNews.LATENCY

    @staticmethod
    def _build_notification_context(
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        *,
        is_recovery: bool,
        reporting: Collection[CheckResult] = (),
    ) -> NotificationContext:
        """The provider-neutral payload every notification for this fire carries."""
        return replace(
            check_notification(check, check_result),
            alert_name=alert.name,
            alert_description=alert.description,
            is_recovery=is_recovery,
            custom_subject=alert.custom_subject,
            custom_message=alert.custom_message,
            detail=(
                mask_credentials(AlertEvaluationCoreService._ssl_detail(check_result))
                if alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY
                else None
            ),
            news=AlertEvaluationCoreService._news(
                alert, check_result, is_recovery=is_recovery, reporting=reporting
            ),
        )

    @staticmethod
    async def queue_for_providers(
        db: AsyncSession,
        alert_id: UUID,
        context: NotificationContext,
        decision: SendDecision,
        *,
        state_key: str,
        check_id: UUID | None,
        agent_id: UUID | None = None,
        check_result_id: UUID | None = None,
        check_result_timestamp: datetime | None = None,
    ) -> int:
        """Queue `context` for delivery through each of the alert's live providers.

        Every provider's NotificationLog row records `state_key`, the subject
        (`check_id`, or `agent_id` for an agent_offline alert) and the result
        that triggered it, when one did, and waits as `pending` for the
        delivery worker, which records each provider's outcome on its row.

        Returns:
            How many notification rows were written (0 when the alert has no
            live provider).
        """
        mappings = await AlertCRUD.list_active_notif_mappings_for_alert(db, alert_id)
        provider_ids = [mapping.notification_provider.id for mapping in mappings]
        if not provider_ids:
            return 0
        await NotificationLogCRUD.ask_put_off_again(db, alert_id, check_id, agent_id)
        rows = await NotificationCoreService.queue_notifications(
            db,
            provider_ids,
            context,
            alert_id=alert_id,
            check_result_id=check_result_id,
            check_result_timestamp=check_result_timestamp,
            check_id=check_id,
            agent_id=agent_id,
            notification_hash=state_key,
            is_resend=decision.is_resend,
            resend_count=decision.resend_count,
        )
        return len(rows)

    @staticmethod
    async def _note_cleared(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        view: CheckView,
        decided: Mapping[UUID, datetime] | None = None,
        waiting: Collection[UUID] = (),
    ) -> None:
        """Record the end of an outage the alert announced when no recovery
        told of it (the alert does not notify on recovery, or the recovery was
        snoozed): one `suppressed` row per provider, its state key the clear
        state's. De-duplication reads the alert's last row, so the next outage
        is a new state, announced, not a repeat of the first. A certificate's
        renewal is recorded so when the alert does not notify on recovery, once
        no agent that runs the check sees the old one; one snoozed is told once
        the snooze ends."""
        breach: NotificationLog | None = None
        if alert.trigger_type == AlertTriggerType.THRESHOLD:
            if view.clear(alert.trigger_config):
                breach = await AlertEvaluationCoreService._breach_row(db, alert, check)
        elif (
            alert.trigger_type
            in (
                AlertTriggerType.STATUS_CHANGE,
                AlertTriggerType.REPEATED_FAILURE,
            )
            and view.up
        ):
            breach = await AlertEvaluationCoreService._breach_row(db, alert, check)
        elif (
            alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY
            and not alert.notify_on_recovery
            and AlertEvaluationCoreService._certificate_safe(alert, check_result)
        ):
            last = await AlertCRUD.get_last_notification_for_dedup(
                db, alert.id, check.id, skip_hashes=(PARENT_DOWN,)
            )
            if last is not None and AlertEvaluationCoreService._ssl_warned(last):
                seen = await CheckOutageCoreService.view(
                    db, check, check_result, decided, waiting
                )
                if not seen.waiting and all(
                    AlertEvaluationCoreService._certificate_safe(alert, result)
                    for result in seen.results
                    if AlertEvaluationCoreService._certificate(result)
                ):
                    breach = last
        if breach is None:
            return
        state_key = AlertEvaluationCoreService._compute_alert_state_key(
            alert, check_result, view=view
        )
        mappings = await AlertCRUD.list_active_notif_mappings_for_alert(db, alert.id)
        providers = [mapping.notification_provider.id for mapping in mappings]
        # With no provider to record it against, the outage's own row's: the
        # end is recorded whether or not anyone could have been told.
        now = utc_now()
        await AlertCRUD.add_notification_logs(
            db,
            [
                NotificationLog(
                    alert_id=alert.id,
                    notification_provider_id=provider_id,
                    check_result_id=check_result.id,
                    check_result_timestamp=check_result.timestamp,
                    check_id=check.id,
                    check_success=check_result.success,
                    check_latency_ms=check_result.latency_ms,
                    status=NotificationStatus.SUPPRESSED.value,
                    error_message=RECOVERY_NOT_ANNOUNCED,
                    notification_hash=state_key,
                    sent_at=now,
                )
                for provider_id in providers or [breach.notification_provider_id]
            ],
        )

    @staticmethod
    async def start_afresh(
        db: AsyncSession, alert: Alert, check_ids: Collection[UUID] | None = None
    ) -> int:
        """Set apart each outage, breach, silence or certificate warning the alert
        last told of, as it covers these checks again (all of its checks by
        default); how many.

        While it was off nothing saw whether that outage ended, so what it told
        of before says nothing of an outage it finds now: one `suppressed` row
        in a state of its own (`told_before`), and what it finds next is
        announced: an outage, whether a new one or one that has gone on
        throughout, or the end of the one it told of. An outage still on its way
        to everybody is left: it is told once, when it arrives. A silence is
        known to have ended by the data since: that one is left too, for the
        silence pass to tell of its end.
        """
        last_told, state = await AlertEvaluationCoreService._open_outages(
            db, alert, check_ids
        )
        on_their_way = await NotificationLogCRUD.on_their_way(db, last_told)
        open_rows = [row for row in last_told if row.id not in on_their_way]
        now = utc_now()
        await AlertCRUD.add_notification_logs(
            db,
            [
                NotificationLog(
                    alert_id=alert.id,
                    notification_provider_id=row.notification_provider_id,
                    check_result_id=row.check_result_id,
                    check_result_timestamp=row.check_result_timestamp,
                    check_id=row.check_id,
                    agent_id=row.agent_id,
                    status=NotificationStatus.SUPPRESSED.value,
                    error_message=SWITCHED_ON_AGAIN,
                    notification_hash=told_before(state),
                    sent_at=now,
                )
                for row in open_rows
            ],
        )
        return len(open_rows)

    @staticmethod
    async def _open_outages(
        db: AsyncSession, alert: Alert, check_ids: Collection[UUID] | None
    ) -> tuple[list[NotificationLog], str]:
        """The alert's last row for each subject (a check of `check_ids`, or an
        agent) it last told an outage of, and the state of such an outage."""
        if alert.trigger_type == AlertTriggerType.AGENT_OFFLINE:
            return (
                await AlertEvaluationCoreService._open_agent_outages(
                    db, alert, check_ids
                ),
                AGENT_OFFLINE,
            )
        last = await AlertCRUD.last_words(
            db, alert.id, skip_hashes=(PARENT_DOWN,), check_ids=check_ids
        )
        if alert.trigger_type == AlertTriggerType.SSL_CERT_EXPIRY:
            again = told_before(CERTIFICATE_WARNED)
            return [
                row
                for row in last
                if AlertEvaluationCoreService._ssl_warned(row)
                and row.notification_hash != again
            ], CERTIFICATE_WARNED
        if alert.trigger_type == AlertTriggerType.NO_DATA:
            silent = [row for row in last if row.notification_hash == CHECK_SILENT]
            newest = await CheckResultCRUD.newest_result_times(
                db, [row.check_id for row in silent if row.check_id is not None]
            )
            return [
                row
                for row in silent
                if row.check_id is not None
                and newest.get(row.check_id, row.sent_at) <= row.sent_at
            ], CHECK_SILENT
        breach_key = AlertEvaluationCoreService._breach_key(alert)
        if breach_key is None:
            return [], ""
        return [
            row
            for row in last
            if AlertEvaluationCoreService._comparable_key(alert, row.notification_hash)
            == breach_key
        ], breach_key

    @staticmethod
    async def _open_agent_outages(
        db: AsyncSession, alert: Alert, check_ids: Collection[UUID] | None
    ) -> list[NotificationLog]:
        """The alert's last row for each agent it told was offline and that has
        sent nothing since. With `check_ids`, checks the alert came to cover, only
        the agents it covers through them alone: it never stopped watching one
        that another of its checks may run on."""
        offline = [
            row
            for row, last_seen in await AlertCRUD.last_agent_words(db, alert.id)
            if row.notification_hash == AGENT_OFFLINE
            and (last_seen is None or last_seen <= row.sent_at)
        ]
        if check_ids is None or not offline:
            return offline
        off = {
            check_id
            for _, check_id in await AlertCoverageCRUD.switched_off_pairs(
                db, [alert.id]
            )
        }
        own = None if alert.is_global else await AlertCRUD.list_check_ids(db, alert.id)
        filters = (
            AlertCoverageCoreService.filters(alert.trigger_config)
            if alert.is_global
            else None
        )
        gained: set[UUID] = set()
        kept: set[UUID] = set()
        for check, _, pool in await AgentAssignmentCoreService.assigned_agents_by_check(
            db
        ):
            if (
                check.id not in off
                and (own is None or check.id in own)
                and AlertCoverageCoreService.matches(filters, check)
            ):
                (gained if check.id in check_ids else kept).update(a.id for a in pool)
        return [row for row in offline if row.agent_id in gained - kept]

    @staticmethod
    async def _handle_parent_suppression(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
    ) -> bool:
        """Suppress while a check it depends on, at any distance, is down
        (`CheckOutageCoreService.down_above`)."""
        down = await CheckOutageCoreService.down_above(db, check, check_result)
        if down is None:
            return False

        reason = f"Suppressed: {down.told()}"
        # Distinct state key so dedup treats "parent down → parent up" as a transition
        # and the child's real alert state can fire when the parent recovers.
        state_key = AlertEvaluationCoreService._compute_alert_state_key(
            alert, check_result, parent_down=True
        )

        # Route the suppression-row write through the same dedup that
        # `_fire_alert` uses, so steady-state parent-down doesn't produce one row per
        # check execution. The first time the leaf enters parent-down we write a row
        # for the audit trail; subsequent ticks see the same hash and skip.
        should_log = await AlertEvaluationCoreService._should_log_suppression(
            db, alert, check, state_key
        )

        if should_log:
            mappings = await AlertCRUD.list_active_notif_mappings_for_alert(
                db, alert.id
            )
            now = utc_now()
            await AlertCRUD.add_notification_logs(
                db,
                [
                    NotificationLog(
                        alert_id=alert.id,
                        notification_provider_id=mapping.notification_provider.id,
                        check_result_id=check_result.id,
                        check_result_timestamp=check_result.timestamp,
                        check_id=check.id,
                        check_success=check_result.success,
                        check_latency_ms=check_result.latency_ms,
                        status=NotificationStatus.SUPPRESSED.value,
                        error_message=reason,
                        notification_hash=state_key,
                        sent_at=now,
                    )
                    for mapping in mappings
                ],
            )

            logger.info(
                "Notification suppressed - a check it depends on is down (first occurrence)",
                extra={
                    "alert_name": alert.name,
                    "alert_id": str(alert.id),
                    "check_name": check.display_name,
                    "check_id": str(check.id),
                    "parent_check_id": str(check.depends_on_check_id),
                    "down_check_id": str(down.check.id),
                },
            )
        return True

    @staticmethod
    async def _should_log_suppression(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        state_key: str,
    ) -> bool:
        """Whether to write a suppression row for this alert+check+state.

        Returns True only on transitions into the suppression state (or first contact).
        Uses the same dedup-relevant lookup as `_should_send_notification` so audit
        rows aren't duplicated tick-by-tick.
        """
        last_notification = await AlertCRUD.get_last_notification_for_dedup(
            db, alert.id, check.id
        )
        if last_notification is None:
            return True
        if last_notification.notification_hash is None:
            # Legacy row without a state key — write one row to seed the new dedup,
            # then steady-state takes over.
            return True
        return last_notification.notification_hash != state_key

    @staticmethod
    async def _should_send_notification(
        db: AsyncSession,
        alert: Alert,
        check: Check,
        check_result: CheckResult,
        *,
        view: CheckView | None = None,
    ) -> SendDecision:
        """Decide whether to send and, if so, classify the send as fresh vs resend.

        Returned `SendDecision` carries:
        - `send`: True to proceed, False to skip
        - `is_resend`: True only when this fire is a same-state resend after the
          configured `resend_interval_minutes`. False on first contact and state
          transitions. Written through to `notification_logs.is_resend`.
        - `resend_count`: 0 on fresh fires, `prior_count + 1` on resends, the
          prior count on an outage told late. Written
          through to `notification_logs.resend_count`. If `alert.max_resends` is
          configured and the count would exceed it, returns `send=False`.

        De-duplication strategy:
        - Snoozed alert-check pair → skip
        - Hash key changed (or legacy `check_result.success` changed) → fresh send
        - Same state, an outage that reached nobody, and now can → told late
        - Same state, no resend interval configured → skip
        - Same state, resend interval elapsed, under max_resends → resend
        """
        if await AlertEvaluationCoreService._is_snoozed(db, alert, check):
            return SendDecision(send=False, is_resend=False, resend_count=0)

        # Most recent dedup-relevant notification row (any status that represents
        # "we already audited this alert+check," not just successful delivery):
        # counting only `sent` would forget the state each time delivery failed.
        # A parent's outage over the check is not the check's own state: an
        # outage that outlasts it is the one announced before it.
        last_notification = await AlertCRUD.get_last_notification_for_dedup(
            db, alert.id, check.id, skip_hashes=(PARENT_DOWN,)
        )

        # No previous notification - always send (fresh state, not a resend)
        if not last_notification:
            logger.debug("No previous notification found - sending")
            return SendDecision(send=True, is_resend=False, resend_count=0)

        if await AlertEvaluationCoreService._state_changed_since(
            db, alert, check_result, last_notification, view=view
        ):
            # State changed — not a resend, restart the resend counter
            return SendDecision(send=True, is_resend=False, resend_count=0)

        return await AlertEvaluationCoreService.same_state_decision(
            db, alert, last_notification
        )

    @staticmethod
    async def same_state_decision(
        db: AsyncSession, alert: Alert, last_notification: NotificationLog
    ) -> SendDecision:
        """Same state as last time: announced as new when it is an outage nobody
        was told of and someone now can be, else resent as the alert asks. The
        resends counted so far stay counted: `max_resends` is the outage's."""
        if await AlertTellingCoreService.due_again(db, alert, last_notification):
            return SendDecision(
                send=True,
                is_resend=False,
                resend_count=last_notification.resend_count or 0,
            )
        return AlertEvaluationCoreService.resend_decision(alert, last_notification)

    @staticmethod
    async def _is_snoozed(db: AsyncSession, alert: Alert, check: Check) -> bool:
        """Whether this alert-check pair is snoozed right now."""
        mapping = await AlertCRUD.get_check_mapping(db, alert.id, check.id)
        if not (mapping and mapping.snoozed_until):
            return False

        if mapping.snoozed_until > utc_now():
            logger.debug(
                "Alert-check relationship is snoozed - skipping notification",
                extra={
                    "snoozed_until": str(mapping.snoozed_until),
                    "alert_name": alert.name,
                    "alert_id": str(alert.id),
                    "check_name": check.display_name,
                    "check_id": str(check.id),
                },
            )
            return True

        logger.debug(
            "Alert-check relationship snooze expired - resuming notifications",
            extra={
                "alert_name": alert.name,
                "alert_id": str(alert.id),
                "check_name": check.display_name,
                "check_id": str(check.id),
            },
        )
        return False

    @staticmethod
    async def _state_changed_since(
        db: AsyncSession,
        alert: Alert,
        check_result: CheckResult,
        last_notification: NotificationLog,
        *,
        view: CheckView | None = None,
    ) -> bool:
        """Whether the alert has left the state `last_notification` recorded."""
        if last_notification.notification_hash is not None:
            # Hash-based dedup. The key encodes the alert's logical
            # state — for SSL it includes the threshold band, for status_change it's
            # up/down, for threshold it's the metric+operator+value tuple. A different
            # key means the alert moved to a new state and the operator should know.
            current_state_key = AlertEvaluationCoreService._compute_alert_state_key(
                alert, check_result, view=view
            )
            if (
                AlertEvaluationCoreService._comparable_key(
                    alert, last_notification.notification_hash
                )
                == current_state_key
            ):
                return False
            logger.debug(
                "Alert state changed - sending notification",
                extra={
                    "from_state": last_notification.notification_hash,
                    "to_state": current_state_key,
                },
            )
            return True

        # A row with no hash recorded falls back to comparing
        # check_result.success: imprecise for metric-based triggers, and such
        # rows age out under retention.
        last_check_result = (
            await AlertCRUD.get_check_result_by_id(
                db, last_notification.check_result_id
            )
            if last_notification.check_result_id is not None
            else None
        )
        if not last_check_result:
            logger.debug(
                "Last notification's check result not found (retention?) - sending"
            )
            return True
        if last_check_result.success != check_result.success:
            logger.debug(
                "Status changed (legacy dedup) - sending notification",
                extra={
                    "from_status_success": last_check_result.success,
                    "to_status_success": check_result.success,
                },
            )
            return True
        return False

    @staticmethod
    def resend_decision(
        alert: Alert, last_notification: NotificationLog
    ) -> SendDecision:
        """Same state as last time: resend only once the alert's interval has
        elapsed, and never past `max_resends`."""
        if alert.resend_interval_minutes is None:
            # No resend configured - don't send duplicate
            logger.debug("Resend not configured - skipping duplicate notification")
            return SendDecision(send=False, is_resend=False, resend_count=0)

        # Check if enough time has passed
        time_since_last = utc_now() - last_notification.sent_at
        minutes_since_last = time_since_last.total_seconds() / 60

        if minutes_since_last < alert.resend_interval_minutes:
            logger.debug(
                "Within resend interval - skipping notification",
                extra={
                    "minutes_since_last": round(minutes_since_last, 1),
                    "resend_interval_minutes": alert.resend_interval_minutes,
                },
            )
            return SendDecision(send=False, is_resend=False, resend_count=0)

        logger.debug(
            "Resend interval passed - sending notification",
            extra={
                "minutes_since_last": round(minutes_since_last, 1),
                "resend_interval_minutes": alert.resend_interval_minutes,
            },
        )
        # Same state, interval elapsed — this IS a resend.
        # Increment from the prior row's count; if max_resends configured, gate it.
        prior_count = last_notification.resend_count or 0
        next_count = prior_count + 1
        if alert.max_resends is not None and next_count > alert.max_resends:
            logger.debug(
                "Max resends reached - skipping notification",
                extra={
                    "max_resends": alert.max_resends,
                    "prior_count": prior_count,
                },
            )
            return SendDecision(send=False, is_resend=True, resend_count=prior_count)
        return SendDecision(send=True, is_resend=True, resend_count=next_count)
