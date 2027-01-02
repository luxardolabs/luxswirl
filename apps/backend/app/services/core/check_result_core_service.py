"""
CheckResult service - business logic for check result operations and analytics.
"""

import math
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import Row
from sqlalchemy.ext.asyncio import AsyncSession
from uuid_extensions import uuid7

from app.core.clock_lead import (
    FUTURE_REFUSAL_PURGE_BATCH,
    FUTURE_REFUSAL_SHOWN_FOR,
    RESULT_CLOCK_TOLERANCE,
    clock_state,
    next_clock_lag,
    next_clock_state,
)
from app.core.datetime_utils import utc_now
from app.core.exceptions import AgentNotFoundException
from app.core.ssl_expiry import ssl_expiry_fields
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.agent_crud import AgentCRUD
from app.crud.check_crud import CheckCRUD
from app.crud.check_result_crud import (
    AggregateRow,
    CheckResultCRUD,
    ResultCounts,
    UptimeCounts,
)
from app.crud.check_run_crud import CheckRunCRUD
from app.crud.long_read_crud import LongReadCRUD
from app.crud.refused_future_result_crud import RefusedFutureResultCRUD
from app.models.agent_model import Agent
from app.models.check_result_model import CheckResult
from app.models.enum_model import CheckHealthStatus, ClockState
from app.schemas.agent_schema import AgentOption
from app.schemas.check_artifact_schema import CheckArtifactResponse
from app.schemas.check_result_schema import (
    AgentReportRequest,
    AgentReportSubmission,
    CheckResultCreate,
    CheckRun,
    KeptAnswer,
    RecentCheckResult,
    ReportDelivery,
    StatusBarResult,
    metrics_json,
)
from app.schemas.check_schema import CheckStatusInfo, SearchText
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_core_service import AgentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.alert_decision_core_service import AlertDecisionCoreService
from app.services.core.metrics_collector_core_service import MetricsCollectorCoreService
from app.services.core.settings_core_service import SettingsCoreService
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.check_result")


# How old a result from an agent that does not say which are late may be and still be
# in time: a check runs, and its result waits for its batch, for less.
LATE_UNSAID = timedelta(minutes=10)
# How many of a check's newest runs a person picks one from, and how many failed ones
# older than those.
RECENT_RUNS = 50
# How far from a report's own results a stored one with the same id is looked for: an id
# is made for each run, and a report sent again holds the runs it held.
REUSED_ID_WITHIN = timedelta(hours=1)
_FIRST_YEAR_OVER = datetime(2, 1, 1, tzinfo=UTC)


class _ClockNote(NamedTuple):
    """A change to the agent row's clock lead, or lag: its seconds, None to clear."""

    seconds: int | None


def _refusal_key(check_id: UUID, sent_id: str | None, stamped_at: datetime) -> UUID:
    """The id a refused result is counted once by: the id the agent sent for
    it (`sent_id`, text that need not be a UUID), parsed, or, with none or
    one that is no UUID, one derived from its check and timestamp, the key
    its stored result would have."""
    if sent_id:
        try:
            return UUID(sent_id)
        except ValueError:
            pass
    return uuid5(NAMESPACE_URL, f"luxswirl:refused:{check_id}:{stamped_at.isoformat()}")


def _in_utc(when: datetime) -> datetime:
    """`when` with its zone; a timestamp with no zone is UTC, as the database
    stores it. Every result of a report is held in this one form, so results
    sent with and without a zone compare with each other."""
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class CheckResultCoreService:
    """Service for check result operations and analytics."""

    @staticmethod
    @spanned()
    async def certificate_warning_days(db: AsyncSession) -> tuple[int, int]:
        """The days before a certificate's expiry at which it is shown as a warning, and
        as critical, as the operator set them. Read once for a whole report."""
        return (
            await SettingsCoreService.get_setting(
                db, "alert.ssl_cert_warning_days", default=30
            ),
            await SettingsCoreService.get_setting(
                db, "alert.ssl_cert_critical_days", default=14
            ),
        )

    @staticmethod
    def compute_ssl_cert_info(
        raw_cert_data: dict[str, Any], warning_days: tuple[int, int]
    ) -> dict[str, Any]:
        """
        Compute SSL certificate expiration info from raw cert data.

        Args:
            raw_cert_data: Raw cert data from check (expiration_date, valid_from, issuer, subject)
            warning_days: What `certificate_warning_days` read

        Returns:
            Dictionary with computed cert info including days_until_expiration, expired, expires_soon
        """
        warning, critical = warning_days
        return {
            **raw_cert_data,
            **ssl_expiry_fields(
                raw_cert_data.get("expiration_date"),
                warning_days=warning,
                critical_days=critical,
            ),
        }

    @staticmethod
    def validate_results(
        submission: AgentReportSubmission,
    ) -> tuple[list[CheckResultCreate], int]:
        """Validate each result of a submission on its own.

        A result the schema refuses (an HTTP status outside 100-599, an error
        text over its limit, a missing field) is logged and counted, the same
        way a result for an unknown check is; the others are kept. The log line
        names the result and the failing fields, never the submitted values.

        Returns:
            The valid results, and how many were refused.
        """
        valid: list[CheckResultCreate] = []
        refused = 0
        for raw in submission.checks:
            try:
                valid.append(CheckResultCreate.model_validate(raw))
            except ValidationError as exc:
                refused += 1
                logger.warning(
                    "Invalid check result in report - skipping result",
                    extra={
                        "check_id": str(raw.get("check_id"))[:64],
                        "display_name": str(raw.get("display_name"))[:255],
                        "agent_id": str(submission.agent_id),
                        "invalid_fields": [
                            {
                                "field": ".".join(str(part) for part in error["loc"]),
                                "error": error["type"],
                            }
                            for error in exc.errors(include_input=False)
                        ],
                    },
                )
        return valid, refused

    @staticmethod
    def _delivery(submission: AgentReportSubmission) -> ReportDelivery:
        """Which of the submission's results could not be sent when they were due,
        and whether more are to follow, as the agent says. One from before it did
        is judged by how old each result was, by its own clock, as it sent them."""
        sent_at = submission.timestamp
        if "stored_left" in submission.model_fields_set:
            late_through = submission.late_through
            # A moment past the report's own time is no cut that has ended.
            if late_through is not None and (
                sent_at is None or _in_utc(late_through) > _in_utc(sent_at)
            ):
                late_through = None
            return ReportDelivery(
                stored=submission.stored,
                late_through=None if late_through is None else _in_utc(late_through),
                stored_left=submission.stored_left,
                report_interval=submission.report_interval,
            )
        # A clock in year 1 has nothing older.
        if sent_at is None or _in_utc(sent_at) < _FIRST_YEAR_OVER:
            return ReportDelivery()
        return ReportDelivery(late_through=_in_utc(sent_at) - LATE_UNSAID)

    @staticmethod
    @spanned()
    async def process_agent_submission(
        db: AsyncSession,
        submission: AgentReportSubmission,
        *,
        verified_key_hash: str | None,
    ) -> dict[str, Any]:
        """Validate a report's results one by one, then process the valid ones.

        The refused results are added to `results_failed`.
        `verified_key_hash` is as `process_agent_report` takes it.
        """
        valid, refused = CheckResultCoreService.validate_results(submission)
        report = AgentReportRequest(
            agent_id=submission.agent_id,
            agent_run_id=submission.agent_run_id,
            timestamp=submission.timestamp,
            delivery=CheckResultCoreService._delivery(submission),
            checks=valid,
        )
        result = await CheckResultCoreService.process_agent_report(
            db, report, verified_key_hash=verified_key_hash
        )
        result["results_failed"] += refused
        # The report is what an agent sends most often, so what tells it of a run.
        result["check_runs_waiting"] = await CheckRunCRUD.any_waiting(
            db, submission.agent_id
        )
        return result

    @staticmethod
    @spanned()
    async def process_agent_report(
        db: AsyncSession,
        report: AgentReportRequest,
        *,
        verified_key_hash: str | None,
    ) -> dict[str, Any]:
        """
        Process a report from an agent containing multiple check results.

        A result timestamped later than the server's clock plus
        `RESULT_CLOCK_TOLERANCE` is counted in `results_failed` and not stored.

        Two signals reach the agent row, apart. The report's own timestamp
        is the agent's clock as it sent the report, and its lead over the
        server's clock alone moves the agent between the clock states of
        `app/core/clock_lead.py`: OK, FAST (an amber "clock N min fast" on the
        agents page) and REFUSING (a red
        "clock N min fast: results may be lost"); `clock_ahead_seconds` and
        `clock_ahead_at` are written only when the state changes
        (`_clock_lead_change`), skipped on a busy row. How far a slow clock is
        behind is kept in the same way (`clock_behind_seconds`,
        `_clock_lag_change`), for the silence alerts and the check's health to
        read its results' ages by. Every result refused as
        in the future is counted on its own, once by its id
        (`refused_future_results`) and per episode (`future_refused_count`
        since `future_refused_since`, restarting after a day with none, and
        `last_future_refusal_at`, shown as a red
        "N results lost (stamped ahead) since ..." for a day), in a plain
        write that is never skipped, so a loss shows whatever the clock says
        now. A report
        that writes either is judged again on the agent's row first, even
        with nothing to store.

        Args:
            db: Database session
            report: Agent report with check results
            verified_key_hash: The key hash the report's key was checked
                against (None for an agent that had none): before anything is
                stored the agent is judged again on its row as stored now
                (`AgentCoreService.require_still_admitted`).

        No alert is decided here: the key of each stored result an enabled
        alert evaluates is queued in this transaction
        (`AlertDecisionCoreService.queue_report_results`), and the alert
        decision worker decides it once this commits. The commit is all the
        agent's answer waits on.

        Returns:
            Processing summary

        Raises:
            AgentBusyException: A delete, say, holds the agent or its checks past
                a request's wait; nothing was stored.
            AgentNotFoundException: The agent does not exist, or was deleted
                while the report was in flight.
            AuthenticationException: The agent's key changed meanwhile.
            AuthorizationException: The agent left active meanwhile.
        """
        agent_id = report.agent_id
        timestamp = report.timestamp or utc_now()
        received_at = utc_now()
        latest_allowed = received_at + RESULT_CLOCK_TOLERANCE

        # Get agent
        agent = await AgentCoreService.get_agent_by_id(db, agent_id)
        if not agent:
            raise AgentNotFoundException(str(agent_id))
        # The results refused as stamped in the future, each by the id it is
        # counted once by.
        future_refused: list[UUID] = []

        logger.info(
            "Processing report from agent",
            extra={
                "agent_name": agent.agent_name,
                "agent_id": str(agent_id),
                "check_count": len(report.checks),
            },
        )

        # No write to the agent row here: a row write at the start of this
        # transaction would hold that lock through the whole insert, timing out
        # the agent's own heartbeat behind it. The heartbeat owns last_seen and
        # the run id.

        results_failed = 0
        warning_days: tuple[int, int] | None = None
        check_display_names: list[str] = []

        # Batch process: collect all check definitions and results

        rows_to_insert: list[dict[str, Any]] = []
        # The trace each result was measured in, by its id.
        traces: dict[UUID, str] = {}
        # Each row's display name, in the same order.
        row_display_names: list[str] = []

        # The checks this agent may report: its manual checks, the replicate
        # checks it is selected for, and the distribute checks whose pool it is in.
        assigned_checks = await AgentAssignmentCoreService.get_reportable_checks(
            db, agent
        )
        check_map = {c.id: c for c in assigned_checks}  # Map by UUID

        # Process each check result
        for check_data in report.checks:
            try:
                # Get check identification (UUID-based)
                check_id = check_data.check_id if check_data.check_id else None
                display_name = check_data.display_name or "unknown"
                check_type = check_data.check_type or "unknown"

                # Get check from database by ID
                if check_id and check_id in check_map:
                    check = check_map[check_id]
                else:
                    # Internal/system checks (like agent health) should NOT be sent via check results
                    # They should use the dedicated heartbeat endpoint instead
                    if check_type == "internal":
                        logger.warning(
                            "Ignoring internal check from agent - "
                            "agent health metrics should be sent via /api/v1/agent/heartbeat",
                            extra={
                                "display_name": display_name,
                                "agent_name": agent.agent_name,
                                "agent_id": str(agent_id),
                            },
                        )
                        results_failed += 1
                        continue

                    # Skip user checks that don't exist in database
                    logger.warning(
                        "Check ID not found for agent - skipping result. "
                        "Check must be created via API or UI first.",
                        extra={
                            "check_id": str(check_id),
                            "display_name": display_name,
                            "agent_name": agent.agent_name,
                            "agent_id": str(agent_id),
                        },
                    )
                    results_failed += 1
                    continue

                # Use check's individual timestamp, not batch timestamp
                check_timestamp = _in_utc(
                    check_data.timestamp if check_data.timestamp else timestamp
                )
                if check_timestamp > latest_allowed:
                    logger.warning(
                        "Check result timestamped in the future - skipping result",
                        extra={
                            "check_id": str(check_id),
                            "display_name": display_name,
                            "agent_name": agent.agent_name,
                            "agent_id": str(agent_id),
                            "result_timestamp": check_timestamp.isoformat(),
                        },
                    )
                    results_failed += 1
                    future_refused.append(
                        _refusal_key(check.id, check_data.result_id, check_timestamp)
                    )
                    continue

                # Process SSL cert info if present in metrics. One of another
                # shape is stored as sent: it costs no result.
                metrics_dict = check_data.metrics or {}
                response = metrics_dict.get("response")
                raw_cert = (
                    response.get("ssl_certificate")
                    if isinstance(response, dict)
                    else None
                )
                if isinstance(response, dict) and isinstance(raw_cert, dict):
                    if warning_days is None:
                        warning_days = (
                            await CheckResultCoreService.certificate_warning_days(db)
                        )
                    response["ssl_certificate"] = (
                        CheckResultCoreService.compute_ssl_cert_info(
                            raw_cert, warning_days
                        )
                    )

                # Convert metrics to JSON if present: the form the schema's
                # metrics limit measured.
                stored_metrics = None
                if metrics_dict:
                    stored_metrics = metrics_json(metrics_dict)

                # Use agent's UUID if provided, otherwise generate one (fallback)
                result_id = None
                if check_data.result_id:
                    try:
                        result_id = UUID(check_data.result_id)
                    except (ValueError, AttributeError) as exc:
                        record_exception_in_span(exc)
                        logger.warning(
                            "Invalid result_id, generating new UUID",
                            extra={"invalid_result_id": str(check_data.result_id)},
                        )
                        result_id = uuid7()
                else:
                    result_id = uuid7()

                # Prepare check result for bulk insert with all fields
                rows_to_insert.append(
                    {
                        "id": result_id,  # agent's UUID (or generated fallback)
                        "agent_id": agent.id,
                        "check_id": check.id,
                        "timestamp": check_timestamp,
                        "success": check_data.success,
                        "latency_ms": check_data.latency_ms,
                        "error": check_data.error,
                        # The category every release reads, and the kind beside it.
                        "error_type": check_data.error_type,
                        "error_kind": check_data.error_kind,
                        "http_status_code": (
                            check_data.http_status_code
                            if hasattr(check_data, "http_status_code")
                            else None
                        ),
                        "http_response_time_ms": (
                            check_data.http_response_time_ms
                            if hasattr(check_data, "http_response_time_ms")
                            else None
                        ),
                        "metrics": stored_metrics,
                        "response_data": check.kept_answer(
                            check_data.success, check_data.response_data
                        ),
                    }
                )

                row_display_names.append(display_name)
                if check_data.traceparent is not None:
                    traces[result_id] = check_data.traceparent

            except Exception as exc:
                record_exception_in_span(exc)
                logger.exception("Error processing check result")
                results_failed += 1

        # Bulk insert. ON CONFLICT DO NOTHING on the (check_id, timestamp) unique
        # index makes agent retries no-ops at the DB level — no catch, no rollback,
        # get_db() owns the commit. Returns only the rows actually inserted; those
        # are the ones the metrics are updated for and whose alerts are decided. (TimescaleDB >= 2.11 inserts into compressed
        # chunks transparently, so late data no longer rejects.)
        # The checks the rows reference, then the agent, locked as the insert's
        # own foreign key checks lock them and in the order an agent delete
        # removes them: a check deleted after the report read it costs its own
        # results, never the report; an agent deleted meanwhile is not found;
        # and a delete arriving now waits for this report. The agent's lock is
        # also where it is judged again: a key revoked or regenerated, or the
        # agent taken out of active, since its key was checked refuses the
        # report, and neither can land after it before this report commits.
        # Either wait ends before the request's statement timeout, and the agent
        # is told to send the report again.
        present = await CheckCRUD.hold_reported(
            db, [row["check_id"] for row in rows_to_insert]
        )
        clock_lead = CheckResultCoreService._clock_lead_change(
            agent, report.timestamp, received_at
        )
        clock_lag = CheckResultCoreService._clock_lag_change(
            agent, report.timestamp, received_at
        )
        # A report that writes nothing of the agent's (no result to store, no
        # clock note to change, no refusal to count) is not judged again: it
        # changes nothing. The admission read also holds the agent row FOR
        # KEY SHARE, which the refusal count below relies on.
        if rows_to_insert or clock_lead or clock_lag or future_refused:
            await AgentCoreService.require_still_admitted(
                db, agent.id, verified_key_hash
            )
        kept_rows: list[dict[str, Any]] = []
        for row, name in zip(rows_to_insert, row_display_names, strict=True):
            if row["check_id"] in present:
                kept_rows.append(row)
                check_display_names.append(name)
        dropped = len(rows_to_insert) - len(kept_rows)
        if dropped:
            results_failed += dropped
            logger.warning(
                "Results for checks deleted while the report was in flight - skipping them",
                extra={
                    "results_skipped": dropped,
                    "agent_name": agent.agent_name,
                    "agent_id": str(agent_id),
                },
            )
        reused = await CheckResultCoreService._reused_ids(db, kept_rows)
        kept_rows = [r for n, r in enumerate(kept_rows) if n not in reused]
        check_display_names = [
            name for n, name in enumerate(check_display_names) if n not in reused
        ]
        skipped = len(reused)

        inserted_results: list[CheckResult] = []
        if kept_rows:
            inserted_results = await CheckResultCRUD.bulk_insert_idempotent(
                db, kept_rows
            )
        if len(inserted_results) < len(kept_rows):
            # Stored already, or its id taken by a report that ran beside this one,
            # whose results could not be seen before it committed.
            reused = await CheckResultCoreService._reused_ids(db, kept_rows)
            check_display_names = [
                name for n, name in enumerate(check_display_names) if n not in reused
            ]
            skipped += len(reused)
        results_processed = len(check_display_names)
        if skipped:
            results_failed += skipped
            logger.warning(
                "Results whose id another result has - skipping them",
                extra={
                    "results_skipped": skipped,
                    "agent_name": agent.agent_name,
                    "agent_id": str(agent_id),
                },
            )

        logger.info(
            "Processed report from agent",
            extra={
                "agent_name": agent.agent_name,
                "agent_id": str(agent_id),
                "results_processed": results_processed,
                "total_checks": len(report.checks),
            },
        )

        # Update the in-memory Prometheus metrics: an instant update on ingestion.

        for check_result in inserted_results:
            try:
                check = check_map[check_result.check_id]
                MetricsCollectorCoreService.update_check_result(
                    check_result, check, agent
                )
            # swallowed-exceptions: per-result metrics update — the results are
            # stored, so one failed gauge must not drop the rest.
            except Exception as exc:
                record_exception_in_span(exc)
                logger.exception("Error updating Prometheus metrics")

        # The agent's row is written once the results are in, so a report holds no
        # write lock on it through its inserts, and before what follows waits for
        # another report of the agent (its row in `agent_backlogs`). The first
        # result of a day makes the day's chunk, whose foreign keys keep every
        # write of `agents` out until that report commits: one that waited there
        # with the agent's backlog held would be waited for in turn. The clock lead
        # and the key's use skip a row another transaction holds, never waited for:
        # the agent's next report writes them. The refusal count is never skipped:
        # each refused result's id is kept first (a report sent again adds none, and
        # counts nothing), and the count grows by the ids added; it waits for a
        # heartbeat holding the row, briefly, and as a locker of the row already
        # (the admission above) never behind an operator's FOR UPDATE queued
        # meanwhile.
        if clock_lead is not None:
            await AgentCRUD.set_clock_ahead(
                db,
                agent.id,
                clock_lead.seconds,
                received_at if clock_lead.seconds is not None else None,
            )
        if clock_lag is not None:
            await AgentCRUD.set_clock_behind(db, agent.id, clock_lag.seconds)
        if future_refused:
            newly_refused = await RefusedFutureResultCRUD.add(
                db, agent.id, future_refused, received_at
            )
            if newly_refused:
                await AgentCRUD.add_future_refusals(
                    db,
                    agent.id,
                    newly_refused,
                    received_at,
                    new_episode_before=received_at - FUTURE_REFUSAL_SHOWN_FOR,
                )
        await AgentKeyCoreService.note_key_used(db, agent.id)

        # The results' alerts are queued for the alert decision worker, never
        # decided here: the report holds the agent's row and its checks only
        # for its reads and inserts. Those it stored alone: a result already
        # stored (the agent sending again a report the server stored but never
        # answered) was queued in the transaction that stored it.
        await AlertDecisionCoreService.queue_report_results(
            db,
            [(result.check_id, result.timestamp) for result in inserted_results],
            delivery=report.delivery,
            agent=agent,
            traces={
                (result.check_id, result.timestamp): traces[result.id]
                for result in inserted_results
                if result.id in traces
            },
        )

        return {
            "status": "ok",
            "agent_id": agent_id,
            "received_at": timestamp,
            "results_processed": results_processed,
            "results_failed": results_failed,
            "check_display_names": check_display_names,
        }

    @staticmethod
    @spanned()
    async def _reused_ids(db: AsyncSession, rows: list[dict[str, Any]]) -> set[int]:
        """Which of `rows` have the id of a result of another check or time, by their
        place: one stored within `REUSED_ID_WITHIN` of the report's results, or one
        earlier in the report. One stored of the same check and time is the report sent
        again, which the insert leaves as it is."""
        if not rows:
            return set()
        times = [row["timestamp"] for row in rows]
        stored = await CheckResultCRUD.runs_of_ids(
            db,
            [row["id"] for row in rows],
            min(times) - REUSED_ID_WITHIN,
            max(times) + REUSED_ID_WITHIN,
        )
        first: dict[UUID, tuple[UUID, datetime]] = {}
        reused: set[int] = set()
        for place, row in enumerate(rows):
            run = (row["check_id"], row["timestamp"])
            held = stored.get(row["id"])
            if (held and run not in held) or first.setdefault(row["id"], run) != run:
                reused.add(place)
        return reused

    @staticmethod
    def _clock_lead_change(
        agent: Agent, sent_at: datetime | None, received_at: datetime
    ) -> _ClockNote | None:
        """How the agent row's clock lead changes with this report, or None.

        The lead is the report's timestamp (the agent's clock as it sent the
        report, every POST, replays included) less the server's clock as it
        arrived, so it is measured fresh by each report: a replayed backlog,
        a late batch or a server clock that jumped and came back never holds
        it. The lead moves the agent between the three states of
        `app/core/clock_lead.py` (OK, FAST, REFUSING), each left only past a
        dead band.

        The results' own stamps never move it: a result refused as in the
        future is counted apart (`future_refused_count`).

        The row is written only when the state changes, with the lead at that
        moment (None for OK). It is judged against the row loaded at the
        report's start (`clock_state` of its stored lead), so a steady or
        hovering clock, at any line, changes nothing and runs no statement. A
        report with no timestamp says nothing about the clock.
        """
        if sent_at is None:
            return None
        # Rounded up, so a lead past a line by a fraction of a second (300.5 s,
        # whose results the tolerance's strict `>` refuses) is stored past it
        # (301) and read back on that side; exactly 300.0 stays 300.
        lead = math.ceil((_in_utc(sent_at) - received_at).total_seconds())
        current = clock_state(agent.clock_ahead_seconds)
        moved_to = next_clock_state(current, lead)
        if moved_to is current:
            return None
        return _ClockNote(None if moved_to is ClockState.OK else lead)

    @staticmethod
    def _clock_lag_change(
        agent: Agent, sent_at: datetime | None, received_at: datetime
    ) -> _ClockNote | None:
        """How the lag kept for the agent's clock changes with this report, or
        None: measured fresh by each report, as the lead is, and written only
        when it moves (`next_clock_lag`)."""
        if sent_at is None:
            return None
        lag = math.floor((received_at - _in_utc(sent_at)).total_seconds())
        kept = next_clock_lag(agent.clock_behind_seconds, lag)
        return None if kept == agent.clock_behind_seconds else _ClockNote(kept)

    @staticmethod
    @spanned()
    async def purge_expired_future_refusals(db: AsyncSession) -> int:
        """Forget at most `FUTURE_REFUSAL_PURGE_BATCH` ids of results refused
        longer ago than the lost-results window (`FUTURE_REFUSAL_SHOWN_FOR`);
        how many were forgotten. A report sent again later than that starts a
        new episode anyway. The caller runs batches, each in its own
        transaction, until one forgets fewer than a full batch."""
        return await RefusedFutureResultCRUD.purge_batch_before(
            db, utc_now() - FUTURE_REFUSAL_SHOWN_FOR, FUTURE_REFUSAL_PURGE_BATCH
        )

    # ------------------------------------------------------------------
    # CRUD delegation methods (used by view services)
    # ------------------------------------------------------------------

    @staticmethod
    @spanned()
    async def get_search_text(db: AsyncSession) -> SearchText:
        """What a search of the checks in use matches. Delegates to CRUD."""
        return await CheckResultCRUD.get_search_text(db)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def get_checks_with_agents_filtered(
        db: AsyncSession,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        search: str | None = None,
        check_ids: list[UUID] | None = None,
        *,
        search_full_target: bool = False,
        exclude_tags: list[str] | None = None,
        searched: SearchText | None = None,
        page_tags: list[str] | None = None,
        skip: int = 0,
        limit: int = 1000,
    ) -> tuple[list[tuple[CheckStatusInfo, AgentOption]], int]:
        """Filtered checks, each with its agent, and the total that match. A search
        matches the whole target when `search_full_target`, for a reader who is shown
        it (`reads_full_target`), else its scheme, host and port; `searched` is what
        `get_search_text` answered, when the caller has read it. `page_tags` are a
        status page's own: a check has one of them and one of `tags`."""
        rows, total = await CheckResultCRUD.get_checks_with_agents_filtered(
            db,
            agent_id=agent_id,
            check_type=check_type,
            status=status,
            tags=tags,
            search=search,
            search_full_target=search_full_target,
            exclude_tags=exclude_tags,
            searched=searched,
            page_tags=page_tags,
            check_ids=check_ids,
            placement=(
                await AgentAssignmentCoreService.placement(db, check_ids)
                if status in set(CheckHealthStatus)
                else None
            ),
            skip=skip,
            limit=limit,
        )
        return [
            (CheckStatusInfo.model_validate(check), AgentOption.model_validate(agent))
            for check, agent in rows
        ], total

    @staticmethod
    @spanned(ids=("agent_id",))
    async def filtered_check_ids(
        db: AsyncSession,
        agent_id: UUID | None = None,
        check_type: str | None = None,
        status: str | None = None,
        tags: list[str] | None = None,
        search: str | None = None,
        *,
        search_full_target: bool = False,
        exclude_tags: list[str] | None = None,
        searched: SearchText | None = None,
        page_tags: list[str] | None = None,
    ) -> list[UUID]:
        """The id of every check `get_checks_with_agents_filtered` counts."""
        return await CheckResultCRUD.filtered_check_ids(
            db,
            agent_id=agent_id,
            check_type=check_type,
            status=status,
            tags=tags,
            search=search,
            search_full_target=search_full_target,
            exclude_tags=exclude_tags,
            searched=searched,
            page_tags=page_tags,
            placement=(
                await AgentAssignmentCoreService.placement(db)
                if status in set(CheckHealthStatus)
                else None
            ),
        )

    @staticmethod
    @spanned()
    async def get_latest_results_batch(
        db: AsyncSession,
        check_ids: list[UUID],
        cutoff_minutes: int = 32,
    ) -> dict[UUID, AggregateRow]:
        """Batch query latest results for checks. Delegates to CRUD."""
        return await CheckResultCRUD.get_latest_results_batch(
            db, check_ids, cutoff_minutes
        )

    @staticmethod
    @spanned()
    async def get_24h_stats_batch(
        db: AsyncSession,
        check_ids: list[UUID],
    ) -> dict[UUID, ResultCounts]:
        """Batch query 24h stats for checks. Delegates to CRUD."""
        return await CheckResultCRUD.get_24h_stats_batch(db, check_ids)

    @staticmethod
    @spanned()
    async def get_current_results_batch(
        db: AsyncSession,
        check_ids: list[UUID],
    ) -> dict[UUID, AggregateRow]:
        """Each check's current result, as its health is read. Delegates to CRUD."""
        return await CheckResultCRUD.get_current_results_batch(
            db,
            check_ids,
            placement=await AgentAssignmentCoreService.placement(db, check_ids),
        )

    @staticmethod
    @spanned()
    async def get_minute_bars_results(
        db: AsyncSession,
        check_ids: list[UUID],
        minutes: int = 15,
    ) -> list[StatusBarResult]:
        """Results for the minute bars: what a bar reads, per result."""
        return [
            StatusBarResult.model_validate(result)
            for result in await CheckResultCRUD.get_minute_bars_results(
                db, check_ids, minutes
            )
        ]

    @staticmethod
    @spanned()
    async def get_status_summary_data(
        db: AsyncSession,
    ) -> dict[str, Any]:
        """Get status summary data. Delegates to CRUD."""
        return await CheckResultCRUD.get_status_summary_data(
            db, placement=await AgentAssignmentCoreService.placement(db)
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_check_with_agent(
        db: AsyncSession,
        check_id: UUID,
    ) -> tuple[CheckStatusInfo, AgentOption] | None:
        """The check and its agent, or None if there is no such check."""
        row = await CheckResultCRUD.get_check_with_agent(db, check_id)
        if row is None:
            return None
        check, agent = row
        return CheckStatusInfo.model_validate(check), AgentOption.model_validate(agent)

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_bucketed_history(
        db: AsyncSession,
        check_id: UUID,
        hours: int,
        *,
        since: datetime | None = None,
        width: timedelta | None = None,
    ) -> list[AggregateRow]:
        """Get time-bucketed history. Delegates to CRUD."""
        return await CheckResultCRUD.get_bucketed_history(
            db, check_id, hours, since=since, width=width
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_raw_results_for_status_bar(
        db: AsyncSession,
        check_id: UUID,
        minutes: int = 30,
    ) -> list[RecentCheckResult]:
        """The check's results over the last `minutes`, for its status bar."""
        return [
            RecentCheckResult.model_validate(result)
            for result in await CheckResultCRUD.get_raw_results_for_status_bar(
                db, check_id, minutes
            )
        ]

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_check_detail_stats(
        db: AsyncSession,
        check_id: UUID,
        hours: int,
        *,
        since: datetime | None = None,
    ) -> AggregateRow:
        """(total, successful, avg_latency, min_latency, max_latency) since `since`,
        or over `hours`."""
        return await CheckResultCRUD.get_check_detail_stats(
            db, check_id, hours, since=since
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_latest_result_for_check(
        db: AsyncSession,
        check_id: UUID,
    ) -> RecentCheckResult | None:
        """The check's most recent result, or None if it has none."""
        result = await CheckResultCRUD.get_latest_result_for_check(db, check_id)
        return None if result is None else RecentCheckResult.model_validate(result)

    @staticmethod
    @spanned(ids=("agent_id",))
    async def count_deleted_with_agent(db: AsyncSession, agent_id: UUID) -> int | None:
        """How many stored results deleting the agent removes; None where there are too
        many to count while somebody waits."""
        return await LongReadCRUD.in_its_time(
            db, lambda: CheckResultCRUD.count_deleted_with_agent(db, agent_id)
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_artifacts_for_result(
        db: AsyncSession,
        check_id: UUID,
        check_result_id: UUID,
        check_result_timestamp: datetime,
    ) -> list[CheckArtifactResponse]:
        """The artifacts one execution of `check_id` produced, metadata only.

        Scoped to the check as well as the result id: the result id is the
        agent's to choose, so an artifact another check's agent uploaded naming
        this result never shows here.
        """
        return [
            CheckArtifactResponse.model_validate(artifact)
            for artifact in await CheckResultCRUD.get_artifacts_for_result(
                db, check_id, check_result_id, check_result_timestamp
            )
        ]

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_results_page(
        db: AsyncSession,
        check_id: UUID,
        since: datetime,
        until: datetime,
        *,
        success: bool | None = None,
        skip: int,
        limit: int,
    ) -> tuple[list[CheckResult], int]:
        """One page of the check's results in [since, until], newest first, and
        how many there are, by `success` when given. Delegates to CRUD."""
        return await CheckResultCRUD.list_page_for_check(
            db, check_id, since, until, success=success, skip=skip, limit=limit
        )

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_result_of_check(
        db: AsyncSession, check_id: UUID, check_result_id: UUID
    ) -> CheckResult | None:
        """One of the check's results by id, or None. Delegates to CRUD."""
        return await CheckResultCRUD.get_result_of_check(db, check_id, check_result_id)

    @staticmethod
    @spanned(ids=("check_id",))
    async def list_recent_runs(
        db: AsyncSession, check_id: UUID, since: datetime, keep: Collection[UUID]
    ) -> list[CheckRun]:
        """The check's runs since `since` a person picks one from, newest first: the
        newest RECENT_RUNS, then as many failed ones older than those, so that a
        failure now and then is not pushed off the list by the runs that passed.
        Those of `keep` are among them however old."""
        rows = await CheckResultCRUD.list_runs(
            db, check_id, limit=RECENT_RUNS, since=since
        )
        if len(rows) == RECENT_RUNS:
            rows += await CheckResultCRUD.list_runs(
                db,
                check_id,
                limit=RECENT_RUNS,
                since=since,
                before=rows[-1].timestamp,
                success=False,
            )
        for result_id in set(keep) - {row.id for row in rows}:
            rows += await CheckResultCRUD.list_runs(
                db, check_id, limit=1, result_id=result_id
            )
        runs = [CheckRun.model_validate(row) for row in rows]
        return sorted(runs, key=lambda run: run.timestamp, reverse=True)

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_latest_kept_answer(
        db: AsyncSession, check_id: UUID, since: datetime
    ) -> KeptAnswer | None:
        """The start of the newest failed answer the check kept since `since`.
        Delegates to CRUD."""
        return await CheckResultCRUD.get_latest_kept_answer(db, check_id, since)

    @staticmethod
    @spanned(ids=("check_id",))
    async def get_latest_result_row(
        db: AsyncSession, check_id: UUID
    ) -> CheckResult | None:
        """The check's most recent result, whole. Delegates to CRUD."""
        return await CheckResultCRUD.get_latest_result_for_check(db, check_id)

    @staticmethod
    @spanned()
    async def get_check_result_by_id(
        db: AsyncSession,
        check_result_id: UUID,
    ) -> CheckResult | None:
        """Get a single check result by id. Delegates to CRUD."""
        return await CheckResultCRUD.get_check_result_by_id(db, check_result_id)

    @staticmethod
    @spanned()
    async def get_uptime_counts_bulk(
        db: AsyncSession,
        check_ids: Sequence[UUID],
        windows_hours: Sequence[int],
    ) -> UptimeCounts:
        """Each check's (results, successful) in each window. Delegates to CRUD."""
        return await CheckResultCRUD.get_uptime_counts_bulk(
            db, check_ids, windows_hours
        )

    @staticmethod
    @spanned()
    async def get_last_failure_timestamps_bulk(
        db: AsyncSession,
        check_ids: list[UUID],
        hours: int = 168,
    ) -> list[Row[UUID, datetime]]:
        """Bulk last failure timestamps. Delegates to CRUD."""
        return await CheckResultCRUD.get_last_failure_timestamps_bulk(
            db, check_ids, hours
        )

    @staticmethod
    @spanned()
    async def get_results_for_status_bars_bulk(
        db: AsyncSession,
        check_ids: list[UUID],
        minutes: int = 32,
    ) -> list[StatusBarResult]:
        """Bulk results for status bars, newest first within each check."""
        return [
            StatusBarResult(
                check_id=check_id,
                timestamp=timestamp,
                success=success,
                latency_ms=latency_ms,
                http_status_code=http_status_code,
            )
            for (
                check_id,
                timestamp,
                success,
                latency_ms,
                http_status_code,
            ) in await CheckResultCRUD.get_results_for_status_bars_bulk(
                db, check_ids, minutes
            )
        ]

    @staticmethod
    @spanned()
    async def get_bucketed_status_bars_bulk(
        db: AsyncSession,
        check_ids: list[UUID],
        minutes: int = 32,
        bucket_minutes: int = 1,
    ) -> list[AggregateRow]:
        """Bucketed/aggregated status bars for larger time ranges. Delegates to CRUD."""
        return await CheckResultCRUD.get_bucketed_status_bars_bulk(
            db, check_ids, minutes, bucket_minutes
        )
