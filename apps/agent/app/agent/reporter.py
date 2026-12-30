"""
Result reporter for the LuxSwirl agent.

Stores batches the server could not take yet in a local SQLite database with
gzip-compressed payloads, and replays them. A batch the server itself refuses
as invalid (a 400/422 in its JSON error envelope) goes to the `dead_letters`
table instead (see `dead_letter`), so it never blocks the queue behind it. Automatically migrates legacy JSON file
storage on first startup.
"""

import asyncio
import contextlib
import gzip
import json
import logging
import sqlite3
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from app.agent import server_api
from app.agent.dead_letter import (
    CREATE_DEAD_LETTERS,
    Delivery,
    classify_response,
    count_dead_letters,
    dead_letters_ever,
    error_detail,
    insert_dead_letter,
    prune_dead_letters,
)
from app.agent.emergency_alert import EmergencyAlerts, server_found
from app.agent.report_storage import ReportStorage, StorageUnavailableError
from app.agent.result_limits import fit_result, json_body
from app.core.telemetry import (
    record_exception_in_span,
    set_span_attribute,
    spanned,
)
from app.core.tracing import finish_report, link_runs, traced
from app.shared.agent_protocol import response_data
from app.shared.logger import get_logger

# SQL constants
_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS pending_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    batch_size INTEGER NOT NULL,
    payload BLOB NOT NULL
)
"""
_CREATE_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_created_at ON pending_batches(created_at)"
)

# Between two fetches of a backlog that is going through.
_BETWEEN_REPLAYS_SECONDS = 0.1
# How long a stop tries to send the results it still holds before it stores them.
FINAL_SEND_SECONDS = 2.0


class StoredBatch(NamedTuple):
    """A pending batch read back from SQLite for replay."""

    row_id: int
    created_at: float
    checks: list[dict[str, Any]]


class Reporter:
    """Reporter class for sending check results to the server."""

    def __init__(self, config: dict[str, Any]):
        """Initialize the reporter.

        Args:
            config: Configuration dictionary
        """
        self.config = config
        self.logger = get_logger("luxswirl.reporter")

        # Get reporter-specific config
        self.reports_url = server_api.reports_url(config)
        self.auth_key = config.get("auth_key")
        # Note: agent_id read from config dynamically to support late registration

        # Retry configuration
        self.max_retries = config.get("report_max_retries", 3)
        self.retry_delay = config.get("report_retry_delay", 2)

        # Local storage for failed reports
        self.storage_path = Path(config.get("report_storage_path", "reports"))
        self.enable_local_storage = config.get("enable_local_storage", True)
        self.process_interval = config.get("report_process_interval", 10)
        self.max_files_per_batch = config.get("report_max_files_per_batch", 5)
        # Stored rows a size refusal (413) left unchanged: replay reads past
        # them, so they never fill its read window, and retries them once
        # nothing else is left to read.
        self._size_held: set[int] = set()
        self.max_stored_batches = config.get("report_max_stored_batches", 10000)
        self.max_dead_letters = config.get("report_max_dead_letters", 1000)

        # Batching configuration
        self.batch_size = config.get("report_batch_size", 500)
        self.report_interval = config.get("report_interval", 10)
        self.batch_timeout = config.get("report_batch_timeout", 10)

        # Queue limits
        self.max_queue_size = config.get("report_max_queue_size", 5000)
        self.backpressure_threshold = config.get("report_backpressure_threshold", 0.8)

        # Current batch
        self.current_batch: list[dict[str, Any]] = []
        self.batch_lock = asyncio.Lock()
        self.last_sent_time = time.time()  # Initialize to current time

        # Event for signaling flushes
        self.flush_event = asyncio.Event()

        # Client session
        self.client: httpx.AsyncClient | None = None

        # Told what the server answers a report it took (set by the agent).
        self.on_answer: Callable[[dict[str, Any]], None] | None = None

        # Tells a webhook of its own of failures the server cannot be told of (set
        # by the agent); None without one.
        self.emergency: EmergencyAlerts | None = None

        # Flag to control background tasks
        self.running = False
        # Wakes the replay from its waits, or a stop spends its time on them.
        self._stop = asyncio.Event()

        # Background tasks
        self.stored_reports_task: asyncio.Task[None] | None = None
        self.periodic_flush_task: asyncio.Task[None] | None = None
        self.batch_processor_task: asyncio.Task[None] | None = None

        # SQLite connection (used from background thread via to_thread)
        self._db_path = self.storage_path / "pending_reports.db"
        self._storage = ReportStorage(self._db_path)
        self._db_initialized = False

        # When a stop has no time left to send in (monotonic), set by the
        # agent's shutdown; None for no such limit.
        self.stop_by: float | None = None

        # The last moment the server could not be reached, of the latest cut long
        # enough that a batch was given up on; and whether that cut goes on.
        self._cut_through: datetime | None = None
        self._cut_off = False
        # Whether stored batches fail to go while the live ones do.
        self._replay_stuck = False

        # Metrics
        self.metrics = {
            "batches_sent": 0,
            "results_sent": 0,
            "send_failures": 0,
            "dropped_results": 0,
            "flush_count": 0,
            "flush_time_ms": 0,
            "last_batch_size": 0,
            "max_batch_size": 0,
            "last_backlog": 0,
            "start_time": time.monotonic(),
        }

    def _get_db(self) -> sqlite3.Connection:
        """Get a SQLite connection for the current thread.

        Returns:
            A sqlite3.Connection with WAL mode enabled, on a database with its
            tables: one that was moved aside or removed is made anew.
        """
        self.storage_path.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_CREATE_TABLE)
            conn.execute(_CREATE_INDEX)
            conn.execute(CREATE_DEAD_LETTERS)
            conn.commit()
        except BaseException:
            conn.close()
            raise
        return conn

    async def _in_storage[**P, T](
        self, use: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        """`use(*args)` on the local store, in a thread (`ReportStorage.run`).

        Raises:
            StorageUnavailableError: The store cannot be used; already logged.
        """
        return await asyncio.to_thread(lambda: self._storage.run(use, *args, **kwargs))

    def _init_storage_sync(self) -> None:
        """Create the SQLite database and schema (runs in thread)."""
        self._get_db().close()

    async def _init_storage(self) -> None:
        """Initialize SQLite storage and migrate any legacy JSON files. A store
        that cannot be used now is tried again at each later use."""
        if self._db_initialized:
            return
        self._db_initialized = True
        # swallowed-exceptions: logged where it is raised; the agent reports without
        # its local store.
        with contextlib.suppress(StorageUnavailableError):
            await self._in_storage(self._init_storage_sync)
            await self._migrate_json_files()

    def _migrate_json_files_sync(self) -> None:
        """Migrate existing report_*.json files into SQLite (runs in thread)."""
        json_files = sorted(
            self.storage_path.glob("report_*.json"),
            key=lambda p: p.stat().st_ctime,
        )
        if not json_files:
            return

        total = len(json_files)
        self.logger.info(
            "Found legacy JSON report files to migrate",
            extra={"total": total},
        )

        conn = self._get_db()
        migrated = 0
        try:
            batch_of_files = []
            for f in json_files:
                batch_of_files.append(f)
                if len(batch_of_files) >= 100:
                    migrated += self._migrate_file_batch(conn, batch_of_files)
                    self.logger.info(
                        "Migrated stored reports to SQLite",
                        extra={"migrated": migrated, "total": total},
                    )
                    batch_of_files = []

            if batch_of_files:
                migrated += self._migrate_file_batch(conn, batch_of_files)

            self.logger.info(
                "Migration complete",
                extra={"migrated": migrated, "total": total},
            )
        finally:
            conn.close()

    def _migrate_file_batch(self, conn: sqlite3.Connection, files: list[Path]) -> int:
        """Migrate a batch of JSON files into SQLite.

        Returns:
            Number of files successfully migrated.
        """
        count = 0
        for f in files:
            try:
                content = f.read_text()
                report = json.loads(content)
                agent_id = report.get("agent_id", "unknown")
                created_at = report.get("timestamp", f.stat().st_ctime)
                checks = report.get("checks", [])
                compressed = gzip.compress(json.dumps(checks).encode())

                conn.execute(
                    "INSERT INTO pending_batches (agent_id, created_at, batch_size, payload) VALUES (?, ?, ?, ?)",
                    (agent_id, float(created_at), len(checks), compressed),
                )
                conn.commit()
                f.unlink()
                count += 1
            # swallowed-exceptions: the reporter retries and spools to disk; raising would drop results already collected
            except Exception:
                self.logger.warning(
                    "Failed to migrate file",
                    extra={"file_name": f.name},
                    exc_info=True,
                )
        return count

    async def _migrate_json_files(self) -> None:
        """Migrate legacy JSON files into SQLite (async wrapper)."""
        await self._in_storage(self._migrate_json_files_sync)

    async def connect(self) -> None:
        """Open the long-lived HTTP client (one per process, reused for its lifetime).

        Building a client per request pays DNS + TCP + TLS setup on every batch and
        heartbeat and defeats connection pooling; this one is opened once here and
        closed in `close()`.
        """
        if self.client is not None:
            return

        self.client = traced(
            httpx.AsyncClient(
                timeout=30.0,
                headers={
                    "User-Agent": "LuxSwirl-Agent/1.0",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.auth_key}",
                },
            )
        )

    async def close(self) -> None:
        """Close the long-lived HTTP client. Safe to call when never connected."""
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    async def start(self) -> None:
        """Start the reporter."""
        if self.running:
            return

        self.running = True
        self._stop.clear()
        self.last_sent_time = time.time()

        await self.connect()

        # Initialize SQLite storage
        if self.enable_local_storage:
            await self._init_storage()

        # Start the batch processor task
        self.batch_processor_task = asyncio.create_task(self.batch_processor())

        # Start the background task for processing stored reports
        if self.enable_local_storage:
            self.logger.info("Starting stored reports processor")
            self.stored_reports_task = asyncio.create_task(
                self.process_stored_reports()
            )

    async def stop(self) -> None:
        """Stop the reporter and clean up."""
        if not self.running:
            return

        self.logger.info("Stopping reporter")
        await self._send_the_last()
        self.running = False
        self._stop.set()

        # Signal any waiting tasks
        self.flush_event.set()

        try:
            # Flush any pending reports
            if self.current_batch:
                await self.flush()

            # Close the client
            await self.close()
            if self.emergency is not None:
                await self.emergency.aclose()

            # Wait for background tasks to complete with timeout
            tasks: list[asyncio.Task[None]] = []
            if self.stored_reports_task and not self.stored_reports_task.done():
                tasks.append(self.stored_reports_task)

            if self.batch_processor_task and not self.batch_processor_task.done():
                tasks.append(self.batch_processor_task)

            if tasks:
                try:
                    # Wait for tasks with timeout
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True), timeout=5.0
                    )
                except TimeoutError:
                    self.logger.warning("Timed out waiting for reporter tasks to stop")

        # swallowed-exceptions: the reporter retries and spools to disk; raising would drop results already collected
        except Exception:
            self.logger.exception("Error stopping reporter")

        self.logger.info("Reporter stopped")

    async def _send_the_last(self) -> None:
        """Send the results still held, within `FINAL_SEND_SECONDS` and what the
        stop has left. Those the server did not take stay held, for `stop` to
        store: a refusal or a size limit is dealt with when they are replayed."""
        seconds = FINAL_SEND_SECONDS
        if self.stop_by is not None:
            seconds = min(seconds, self.stop_by - time.monotonic())
        async with self.batch_lock:
            batch = self.current_batch
            self.current_batch = []
        if not batch:
            return
        outcome = Delivery.TRANSIENT
        # swallowed-exceptions: the results are stored below, and by `stop`.
        try:
            async with asyncio.timeout(max(0.0, seconds)):
                outcome, _, _ = await self._post_batch(batch)
        except TimeoutError:
            self.logger.warning(
                "No time to send the last results: storing them",
                extra={"result_count": len(batch)},
            )
        finally:
            if outcome is not Delivery.SENT:
                self.current_batch = batch + self.current_batch

    def _stopped(self) -> bool:
        """True once stop() has run.

        A loop re-reads this after every await: stop() runs on another task, so
        the flag can change while this one is suspended. A method call, not the
        bare attribute, so a type checker does not carry a `while self.running`
        narrowing across the await and call the exit branch unreachable.
        """
        return not self.running

    async def _pause(self, seconds: float) -> None:
        """Wait `seconds`, or until the stop."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), seconds)

    async def batch_processor(self) -> None:
        """Process batches asynchronously to avoid blocking result handling."""
        self.logger.info(
            "Starting batch processor",
            extra={"interval_seconds": self.report_interval},
        )

        while self.running:
            try:
                # Wait for flush notification or timeout for periodic flush
                try:
                    await asyncio.wait_for(
                        self.flush_event.wait(), timeout=self.report_interval / 2
                    )
                    self.flush_event.clear()
                except TimeoutError:
                    pass

                # Check if we need to flush based on time or batch size
                current_time = time.time()
                time_since_last_send = current_time - self.last_sent_time
                needs_flush = False

                async with self.batch_lock:
                    batch_size = len(self.current_batch)
                    if batch_size >= self.batch_size or (
                        batch_size > 0 and time_since_last_send >= self.report_interval
                    ):
                        needs_flush = True
                        self.logger.debug(
                            "Batch processor triggering flush",
                            extra={
                                "batch_size": batch_size,
                                "time_since_last_send_seconds": round(
                                    time_since_last_send, 1
                                ),
                            },
                        )

                if needs_flush:
                    start_time = time.perf_counter()
                    await self.flush()
                    elapsed = (time.perf_counter() - start_time) * 1000
                    self.metrics["flush_time_ms"] = elapsed
                    self.metrics["flush_count"] += 1

            except asyncio.CancelledError:
                break
            # swallowed-exceptions: the reporter retries and spools to disk; raising would drop results already collected
            except Exception:
                self.logger.exception("Error in batch processor")

            # Short sleep to prevent CPU spinning
            await asyncio.sleep(0.1)

        self.logger.info("Batch processor stopped")

    async def add_result(self, result: dict[str, Any]) -> None:
        """Add a result to the current batch with graceful degradation.

        The result is first fitted to the server's per-result limits
        (`result_limits.fit_result`), so a long error or an odd HTTP status
        never costs the server-side result.

        Args:
            result: The check result to add
        """
        if not self.running:
            await self.start()

        fit_result(result)

        # Check if we need to apply backpressure
        async with self.batch_lock:
            current_batch_size = len(self.current_batch)

            # If we're getting overwhelmed, start dropping older results
            max_batch_before_drop = int(
                self.max_queue_size * self.backpressure_threshold
            )
            if current_batch_size > max_batch_before_drop:
                self.logger.warning(
                    "Reporter nearing capacity",
                    extra={
                        "current_batch_size": current_batch_size,
                        "max_queue_size": self.max_queue_size,
                    },
                )

            if current_batch_size >= self.max_queue_size:
                self.logger.warning(
                    "Reporter overwhelmed - dropping oldest results",
                    extra={
                        "current_batch_size": current_batch_size,
                        "max_queue_size": self.max_queue_size,
                    },
                )
                # Keep only newest results
                self.current_batch = self.current_batch[-(self.max_queue_size - 1) :]
                self.metrics["dropped_results"] += 1

            # Add the new result
            self.current_batch.append(result)

            # Update metrics
            if current_batch_size > self.metrics["max_batch_size"]:
                self.metrics["max_batch_size"] = current_batch_size
            self.metrics["last_backlog"] = current_batch_size

            # Signal if we've reached batch threshold
            if len(self.current_batch) >= self.batch_size:
                self.logger.debug(
                    "Batch size threshold reached, signaling flush",
                    extra={"batch_size": self.batch_size},
                )
                self.flush_event.set()

    async def flush(self) -> bool:
        """Flush the current batch of results.

        Returns:
            True if the batch was sent successfully, False otherwise
        """
        # Take a snapshot of the current batch under the lock
        async with self.batch_lock:
            if not self.current_batch:
                return True

            # Take a copy of the batch and clear it
            batch = self.current_batch.copy()
            self.current_batch = []

        # Process the batch outside the lock
        self.logger.info(
            "Flushing batch",
            extra={"batch_size": len(batch)},
        )
        success = await self.send_batch(batch)

        return success

    async def send_batch(self, batch: list[dict[str, Any]]) -> bool:
        """Send a batch of results to the server.

        A transient failure stores the batch for replay; a permanent refusal
        (the server's own 400/422 envelope saying the payload is invalid, see
        `dead_letter.classify_response`) dead-letters it, since sending it
        again cannot succeed; a batch over the request size limit (413) is
        sent in halves (`_send_in_parts`).

        Args:
            batch: List of check results to send

        Returns:
            True if the whole batch was sent, False otherwise
        """
        if not batch:
            return True

        return await self._deliver(batch) is Delivery.SENT

    async def _deliver(self, batch: list[dict[str, Any]]) -> Delivery:
        """POST a batch; whatever the server does not take is stored for replay
        (as one batch) or dead-lettered, never dropped.

        Returns:
            SENT when all of it was taken, PERMANENT when some was dead-lettered
            and the rest taken, otherwise what kept the rest from going
            (TRANSIENT or TOO_LARGE).
        """
        outcome, status_code, detail = await self._post_batch(batch)
        if outcome is Delivery.SENT:
            return Delivery.SENT
        if outcome is Delivery.PERMANENT and status_code is not None:
            await self._dead_letter_batch(batch, status_code, detail)
            return Delivery.PERMANENT
        unsent = batch
        if outcome is Delivery.TOO_LARGE:
            outcome, unsent = await self._send_in_parts(batch)
        if unsent:
            await self._store_batch_to_db(unsent)
        return outcome

    async def _send_in_parts(
        self, batch: list[dict[str, Any]], created_at: float | None = None
    ) -> tuple[Delivery, list[dict[str, Any]]]:
        """Send a batch the request size limit refused (413) in halves, each
        split again while still refused, in order. Nothing is stored here.

        A single result the limit still refuses is kept and the split goes on
        past it, so it never holds back the results beside it. It is never
        dead-lettered on a proxy's word: `fit_result` caps a result's long text
        fields far below the body limit a deployment sets, so a 413 on one
        result usually says the route is wrong (a misrouted request, a
        misconfigured proxy), and dead-lettering would empty a misaddressed
        agent's queue. Two refused results with nothing sent say the same of
        the whole route, and the split stops there, as at a transient failure.

        The results not sent come back untried first and refused last, so the
        next try reaches the untried ones before the stop rule can meet the
        refused ones again.

        Args:
            batch: The refused batch.
            created_at: When the batch was first stored, kept on any part the
                server dead-letters; None for a fresh send.

        Returns:
            SENT, or PERMANENT (some parts dead-lettered by the server), when
            every result was dealt with; else TRANSIENT or TOO_LARGE. And the
            results not sent: untried, then refused, each in original order.
        """
        if len(batch) == 1:
            return Delivery.TOO_LARGE, list(batch)
        self.logger.warning(
            "Batch over the request size limit, sending it in parts",
            extra={"result_count": len(batch)},
        )
        work = deque(_halves(batch))
        untried: list[dict[str, Any]] = []
        refused: list[dict[str, Any]] = []
        sent = 0
        stop: Delivery | None = None
        permanent = False
        while work:
            part = work.popleft()
            if stop is not None:
                untried.extend(part)
                continue
            outcome, status_code, detail = await self._post_batch(
                part, stored=None if created_at is None else frozenset()
            )
            if outcome is Delivery.SENT:
                sent += len(part)
            elif outcome is Delivery.PERMANENT and status_code is not None:
                await self._dead_letter_batch(part, status_code, detail, created_at)
                permanent = True
            elif outcome is Delivery.TOO_LARGE and len(part) > 1:
                work.extendleft(reversed(_halves(part)))
            elif outcome is Delivery.TOO_LARGE:
                refused.extend(part)
                if len(refused) >= 2 and not sent:
                    stop = Delivery.TOO_LARGE
            else:
                untried.extend(part)
                stop = Delivery.TRANSIENT
        unsent = untried + refused
        if stop is Delivery.TRANSIENT:
            return Delivery.TRANSIENT, unsent
        if unsent:
            return Delivery.TOO_LARGE, unsent
        return (Delivery.PERMANENT if permanent else Delivery.SENT), unsent

    def _stored_left_sync(self, sending: frozenset[int]) -> bool:
        """Whether batches wait on the disk, but those in `sending` and those a
        size refusal holds."""
        conn = self._get_db()
        try:
            passed_over = json.dumps(sorted(sending | self._size_held))
            return bool(
                conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pending_batches "
                    "WHERE id NOT IN (SELECT value FROM json_each(?)))",
                    (passed_over,),
                ).fetchone()[0]
            )
        finally:
            conn.close()

    async def _stored_left(self, stored: frozenset[int] | None) -> bool:
        """Whether more of what this agent stored is to follow the report. One whose
        stored batches do not go through while its live ones do says no: the
        server would wait for them."""
        if not self.enable_local_storage or not self._db_initialized:
            return False
        if stored is None and self._replay_stuck and not self._cut_off:
            return False
        try:
            return await self._in_storage(self._stored_left_sync, stored or frozenset())
        # swallowed-exceptions: logged where it is raised; none can be sent
        except StorageUnavailableError:
            return False

    async def _payload(
        self, batch: list[dict[str, Any]], *, stored: frozenset[int] | None
    ) -> dict[str, Any]:
        """The report of `batch` as it is sent now; `stored` are the rows it was
        read back from, None for a live one.

        It says which of its results could not be sent when they were due: all of
        a stored batch, and in a live one each whose run began by `late_through`,
        before the server was reached again. And whether more is to follow, so
        the server judges them once it has them all.
        """
        now = datetime.now(UTC)
        late = self._cut_through
        if late is not None and late > now:
            # Kept while the clock ran ahead, set right since: it would name every
            # result from now on.
            late = self._cut_through = None
        return {
            "agent_id": str(self.config.get("agent_id", "unknown")),
            # The agent's clock as it sends, as an ISO-8601 UTC string, as the
            # results carry theirs: the server judges the clock by it, and reads
            # a number past 2e10 as milliseconds.
            "timestamp": now.isoformat(),
            "stored": stored is not None,
            "late_through": late.isoformat() if late and stored is None else None,
            "stored_left": await self._stored_left(stored),
            # How long the server waits for the next live report.
            "report_interval": self.report_interval,
            "checks": batch,
        }

    def _note_unreached(self, *, given_up: bool = False) -> None:
        """Keep when the server was last out of reach of a live report. A failed
        attempt that a retry makes good is no cut: a batch given up on begins one."""
        self._cut_off = self._cut_off or given_up
        if self._cut_off:
            self._cut_through = datetime.now(UTC)

    @spanned(operation="report")
    async def _post_batch(
        self, batch: list[dict[str, Any]], *, stored: frozenset[int] | None = None
    ) -> tuple[Delivery, int | None, str]:
        """POST a batch (`stored`: the rows it was read back from), retrying transient
        failures up to `max_retries`.

        A permanent refusal or a 413 returns at once: resending the same
        body cannot succeed.

        Returns:
            The outcome, the last HTTP status (None for a network error), and
            the server's error detail, scrubbed and truncated.
        """
        self.logger.info(
            "Attempting to send batch",
            extra={"batch_size": len(batch), "reports_url": self.reports_url},
        )

        set_span_attribute("report.results", len(batch))
        set_span_attribute("report.stored", stored is not None)
        link_runs(batch)

        status_code: int | None = None
        detail = ""
        # Whether any attempt found the server, and what the last one says of it.
        answered = False
        found: bool | None = None
        for attempt in range(self.max_retries):
            if self._stopped():
                break
            if attempt > 0:
                self.logger.info(
                    "Retrying batch send",
                    extra={"attempt": attempt + 1, "max_retries": self.max_retries},
                )

            body = _encoded_report(await self._payload(batch, stored=stored))
            try:
                if not self.client:
                    await self.start()
                assert self.client is not None
                resp = await self.client.post(
                    self.reports_url,
                    content=body,
                    headers={"Content-Type": "application/json"},
                )
            except httpx.RequestError as error:
                record_exception_in_span(error)
                self.logger.warning(
                    "Connection error while sending results", exc_info=True
                )
                status_code, detail = None, ""
                found = server_found(error)
            # swallowed-exceptions: the reporter retries and spools to disk; raising would drop results already collected
            except Exception as error:
                record_exception_in_span(error)
                self.logger.exception("Unexpected error while sending results")
                status_code, detail, found = None, "", None
            else:
                found = server_found(resp)
                if found:
                    answered = True
                    self._tell_emergency(batch, stored, unreachable=False)
                status_code = resp.status_code
                outcome = classify_response(status_code, resp.text)
                finish_report(outcome.value, taken=outcome is Delivery.SENT)
                if outcome is Delivery.SENT:
                    if stored is None and self._cut_off:
                        self._cut_off = self._replay_stuck = False
                    self.logger.info(
                        "Successfully sent batch", extra={"batch_size": len(batch)}
                    )
                    self.last_sent_time = time.time()
                    self.metrics["batches_sent"] += 1
                    self.metrics["results_sent"] += len(batch)
                    self.metrics["last_batch_size"] = len(batch)
                    self._tell_answer(resp)
                    return Delivery.SENT, status_code, ""

                detail = error_detail(resp.text)
                if outcome is Delivery.TOO_LARGE:
                    return outcome, status_code, detail
                self.metrics["send_failures"] += 1
                if outcome is Delivery.PERMANENT:
                    return outcome, status_code, detail
                self.logger.warning(
                    "Failed to send results",
                    extra={"status_code": status_code, "response_text": detail},
                )
                if stored is None:
                    self._note_unreached()
                if self._stopped():
                    break
                await self._pause(self.retry_delay)
                continue

            self.metrics["send_failures"] += 1
            if stored is None:
                self._note_unreached()
            if self._stopped():
                break
            await self._pause(self.retry_delay)

        if stored is None:
            self._note_unreached(given_up=True)
        if found is False and not answered and not self._stopped():
            self._tell_emergency(batch, stored, unreachable=True)
        finish_report(Delivery.TRANSIENT.value, taken=False)
        return Delivery.TRANSIENT, status_code, detail

    def _tell_emergency(
        self,
        batch: list[dict[str, Any]],
        stored: frozenset[int] | None,
        *,
        unreachable: bool,
    ) -> None:
        """Hand a live batch to the agent's own alerts: one the server itself was found
        with, whatever it said, or could not be reached with (`server_found`)."""
        if self.emergency is not None and stored is None:
            self.emergency.note(batch, unreachable=unreachable)

    def _tell_answer(self, response: httpx.Response) -> None:
        """Pass on the answer to a report the server took; one that is not the
        server's own changes nothing of the report."""
        if self.on_answer is None:
            return
        try:
            answer = response_data(response.json())
        except ValueError:
            self.logger.debug("A report's answer could not be read")
            return
        self.on_answer(answer)

    def _dead_letter_batch_sync(
        self,
        batch: list[dict[str, Any]],
        status_code: int,
        detail: str,
        created_at: float | None = None,
    ) -> None:
        """Insert a refused batch into dead_letters and enforce the cap (runs in thread).

        `created_at` is when the batch was first stored; a fresh one is now.
        """
        now = time.time()
        conn = self._get_db()
        try:
            insert_dead_letter(
                conn,
                created_at=now if created_at is None else created_at,
                failed_at=now,
                status_code=status_code,
                detail=detail,
                batch_size=len(batch),
                payload=gzip.compress(json.dumps(batch).encode()),
            )
            self._prune_dead_letters(conn)
            conn.commit()
        finally:
            conn.close()

    def _prune_dead_letters(self, conn: sqlite3.Connection) -> None:
        """Hold dead_letters to `report_max_dead_letters`, oldest pruned first."""
        pruned = prune_dead_letters(conn, self.max_dead_letters)
        if pruned:
            self.logger.warning(
                "Pruned oldest dead-lettered batches",
                extra={"pruned_count": pruned, "cap": self.max_dead_letters},
            )

    async def _dead_letter_batch(
        self,
        batch: list[dict[str, Any]],
        status_code: int,
        detail: str,
        created_at: float | None = None,
    ) -> None:
        """Dead-letter a batch the server refused for good, loudly.

        `created_at` is when the batch was first stored; a fresh one is now.
        Without local storage the batch is only logged: it is never retried.
        """
        self.logger.error(
            "Server refused batch permanently, dead-lettered",
            extra={
                "status_code": status_code,
                "result_count": len(batch),
                "error_detail": detail,
            },
        )
        if not self.enable_local_storage:
            return
        # swallowed-exceptions: the batch was already refused; raising here would take down the reporter loop and every batch after it
        try:
            await self._in_storage(
                self._dead_letter_batch_sync, batch, status_code, detail, created_at
            )
        except StorageUnavailableError:
            self.logger.exception(
                "Dead-lettered batch not kept: there is no local store",
                extra={"result_count": len(batch)},
            )
        except Exception:
            self.logger.exception("Failed to store dead-lettered batch")

    def _store_batch_to_db_sync(self, batch: list[dict[str, Any]]) -> None:
        """Store a failed batch into SQLite with gzip compression (runs in thread)."""
        agent_id = self.config.get("agent_id", "unknown")
        agent_id_str = str(agent_id) if agent_id != "unknown" else "unknown"
        created_at = time.time()
        compressed = gzip.compress(json.dumps(batch).encode())

        conn = self._get_db()
        try:
            conn.execute(
                "INSERT INTO pending_batches (agent_id, created_at, batch_size, payload) VALUES (?, ?, ?, ?)",
                (agent_id_str, created_at, len(batch), compressed),
            )
            conn.commit()

            # Enforce disk cap — prune oldest batches if over limit
            row = conn.execute("SELECT COUNT(*) FROM pending_batches").fetchone()
            total = row[0]
            if total > self.max_stored_batches:
                excess = total - self.max_stored_batches
                conn.execute(
                    "DELETE FROM pending_batches WHERE id IN "
                    "(SELECT id FROM pending_batches ORDER BY created_at ASC LIMIT ?)",
                    (excess,),
                )
                conn.commit()
                self.logger.warning(
                    "Pruned oldest stored batches",
                    extra={
                        "pruned_count": excess,
                        "cap": self.max_stored_batches,
                    },
                )

            self.logger.info(
                "Stored results to SQLite",
                extra={
                    "result_count": len(batch),
                    "compressed_bytes": len(compressed),
                },
            )
        finally:
            conn.close()

    async def _store_batch_to_db(self, batch: list[dict[str, Any]]) -> None:
        """Store a batch of results in SQLite for later sending.

        Args:
            batch: List of check results to store
        """
        if not self.enable_local_storage:
            return

        self.logger.info(
            "Attempting to store batch locally",
            extra={"db_path": str(self._db_path)},
        )

        # swallowed-exceptions: this IS the last resort — the server was already
        # unreachable, which is why the batch is being spooled. Raising here
        # would take down the reporter loop and lose every subsequent batch too,
        # so the results are dropped, loudly, and the agent keeps reporting.
        try:
            await self._in_storage(self._store_batch_to_db_sync, batch)
        except StorageUnavailableError:
            self.logger.exception(
                "Results lost: the server did not take them and there is no local store",
                extra={"result_count": len(batch)},
            )
        except Exception:
            self.logger.exception("Failed to store results to SQLite")

    def _process_stored_reports_sync(self) -> list[StoredBatch]:
        """Fetch pending batches from SQLite for replay (runs in thread).

        Returns:
            The oldest pending batches, ready to send.
        """
        conn = self._get_db()
        try:
            rows = self._read_pending(conn)
            if not rows and self._size_held:
                # Nothing left but rows a size refusal held: retry those.
                self._size_held.clear()
                rows = self._read_pending(conn)

            results = []
            for row_id, created_at, payload in rows:
                try:
                    checks = json.loads(gzip.decompress(payload))
                    # A batch stored by an older release can hold text the
                    # server refuses, or that no request can carry.
                    results.append(
                        StoredBatch(
                            row_id, created_at, [fit_result(each) for each in checks]
                        )
                    )
                # swallowed-exceptions: one corrupt row must not wedge replay of every row behind it
                except Exception:
                    self.logger.warning(
                        "Corrupted stored batch, deleting",
                        extra={"row_id": row_id},
                        exc_info=True,
                    )
                    conn.execute("DELETE FROM pending_batches WHERE id = ?", (row_id,))
                    conn.commit()

            return results
        finally:
            conn.close()

    def _read_pending(self, conn: sqlite3.Connection) -> list[tuple[Any, ...]]:
        """The oldest pending rows not held by a size refusal."""
        return conn.execute(
            "SELECT id, created_at, payload FROM pending_batches "
            "WHERE id NOT IN (SELECT value FROM json_each(?)) "
            "ORDER BY created_at ASC LIMIT ?",
            (json.dumps(sorted(self._size_held)), self.max_files_per_batch),
        ).fetchall()

    def _rewrite_stored_batch_sync(
        self, row_id: int, checks: list[dict[str, Any]]
    ) -> None:
        """Replace a pending row's results with what is left of them, in place:
        same row, same created_at, so the row count never rises and the
        stored-batch cap never prunes another row for it (runs in thread)."""
        conn = self._get_db()
        try:
            conn.execute(
                "UPDATE pending_batches SET batch_size = ?, payload = ? WHERE id = ?",
                (len(checks), gzip.compress(json.dumps(checks).encode()), row_id),
            )
            conn.commit()
        finally:
            conn.close()

    def _delete_stored_batch_sync(self, row_id: int) -> None:
        """Delete a successfully replayed batch from SQLite (runs in thread)."""
        conn = self._get_db()
        try:
            conn.execute("DELETE FROM pending_batches WHERE id = ?", (row_id,))
            conn.commit()
        finally:
            conn.close()

    def _move_to_dead_letters_sync(
        self, row_id: int, status_code: int, detail: str
    ) -> None:
        """Move a pending batch to dead_letters in one transaction (runs in thread).

        The row keeps its original created_at and its compressed payload as is.
        """
        conn = self._get_db()
        try:
            row = conn.execute(
                "SELECT created_at, batch_size, payload FROM pending_batches "
                "WHERE id = ?",
                (row_id,),
            ).fetchone()
            if row is None:
                return
            created_at, batch_size, payload = row
            insert_dead_letter(
                conn,
                created_at=created_at,
                failed_at=time.time(),
                status_code=status_code,
                detail=detail,
                batch_size=batch_size,
                payload=payload,
            )
            conn.execute("DELETE FROM pending_batches WHERE id = ?", (row_id,))
            self._prune_dead_letters(conn)
            conn.commit()
        finally:
            conn.close()

    async def _replay_group(self, group: list[StoredBatch]) -> bool:
        """Replay stored batches as one combined POST.

        On a permanent refusal one of them is bad, so each is retried alone:
        those the server takes are deleted, those it refuses for good move to
        dead_letters. A combined POST over the request size limit (413) is
        retried batch by batch too, and a single stored batch over it is sent
        in halves. Replay never stops at a refused or oversized batch.

        Returns:
            False when a transient failure should end this pass (the batches
            not yet sent stay pending), True otherwise.
        """
        combined = [check for stored in group for check in stored.checks]
        outcome, status_code, detail = await self._post_batch(
            combined, stored=frozenset(stored.row_id for stored in group)
        )

        if outcome is Delivery.SENT:
            for stored in group:
                await self._in_storage(self._delete_stored_batch_sync, stored.row_id)
            self.logger.info(
                "Drained stored batches in one POST",
                extra={"batch_count": len(group), "result_count": len(combined)},
            )
            return True

        if outcome is Delivery.TOO_LARGE and len(group) == 1:
            [stored] = group
            got, unsent = await self._send_in_parts(
                stored.checks, created_at=stored.created_at
            )
            if not unsent:
                await self._in_storage(self._delete_stored_batch_sync, stored.row_id)
            elif unsent != stored.checks:
                # Fewer results, or the refused ones moved behind the untried.
                await self._in_storage(
                    self._rewrite_stored_batch_sync, stored.row_id, unsent
                )
            if got is Delivery.TOO_LARGE:
                # Held: later reads go past it, so it never blocks the rows
                # behind it, and the pass goes on.
                self._size_held.add(stored.row_id)
            return got is not Delivery.TRANSIENT

        if outcome is Delivery.TRANSIENT or status_code is None:
            self.logger.warning(
                "Failed replay POST",
                extra={"batch_count": len(group), "result_count": len(combined)},
            )
            return False

        if len(group) > 1:
            self.logger.warning(
                "Replay POST refused, retrying its batches one by one",
                extra={"batch_count": len(group), "status_code": status_code},
            )
            for stored in group:
                if self._stopped():
                    return False
                if not await self._replay_group([stored]):
                    return False
            return True

        [stored] = group
        self.logger.error(
            "Server refused stored batch permanently, dead-lettered",
            extra={
                "status_code": status_code,
                "result_count": len(stored.checks),
                "error_detail": detail,
            },
        )
        await self._in_storage(
            self._move_to_dead_letters_sync, stored.row_id, status_code, detail
        )
        return True

    async def _replay_pending(self, pending: list[StoredBatch]) -> bool:
        """Replay one fetch of stored batches, combined up to `batch_size` per POST.
        False when a failure that will pass, or the stop, ended it."""
        group: list[StoredBatch] = []
        size = 0
        for stored in pending:
            if self._stopped():
                return False
            # Send before adding if appending would exceed the cap.
            if group and size + len(stored.checks) > self.batch_size:
                if not await self._replay_group(group):
                    return False
                group, size = [], 0
            group.append(stored)
            size += len(stored.checks)

        return bool(group and not self._stopped() and await self._replay_group(group))

    async def process_stored_reports(self) -> None:
        """Process stored reports in the background."""
        self.logger.info(
            "Starting stored reports processor",
            extra={"interval_seconds": self.process_interval},
        )

        while self.running:
            try:
                pending = await self._in_storage(self._process_stored_reports_sync)

                if pending and self.running:
                    self.logger.info(
                        "Found stored batches to process",
                        extra={"pending_count": len(pending)},
                    )
                    self._replay_stuck = not await self._replay_pending(pending)
                    # The rest follows at once: the server holds back what it
                    # tells of this agent's checks until it has it all.
                    if not self._replay_stuck and await self._stored_left(frozenset()):
                        await self._pause(_BETWEEN_REPLAYS_SECONDS)
                        continue

                # Check if we should continue running
                if self._stopped():
                    break

                await self._pause(self.process_interval)

            # swallowed-exceptions: logged where it is raised; the next pass tries again
            except StorageUnavailableError:
                self._replay_stuck = True
                await self._pause(5)
            # swallowed-exceptions: the replay loop must outlive one bad pass, or stored batches never drain
            except Exception:
                self.logger.exception("Error in stored reports processor")
                self._replay_stuck = True

                # Check if we should continue running
                if self._stopped():
                    break

                # Shorter sleep on error
                await self._pause(5)

        self.logger.info("Stored reports processor stopped")

    def _get_metrics_sync(self) -> tuple[int, float | None, int, int]:
        """Get stored report metrics from SQLite (runs in thread).

        Returns:
            Tuple of (pending count, oldest pending timestamp, dead-letter count, those
            there ever were).
        """
        conn = self._get_db()
        try:
            row = conn.execute(
                "SELECT COUNT(*), MIN(created_at) FROM pending_batches"
            ).fetchone()
            return (
                row[0],
                row[1],
                count_dead_letters(conn),
                dead_letters_ever(conn),
            )
        finally:
            conn.close()

    def stored_figures(self) -> dict[str, Any]:
        """What this agent holds on disk: the reports still to send, when the oldest
        was made, and the batches the server refused for good. It blocks.

        Raises:
            StorageUnavailableError: The store cannot be read, so nobody knows.
        """
        count, oldest, dead, ever = 0, None, 0, 0
        if self.enable_local_storage and self._db_initialized:
            count, oldest, dead, ever = self._storage.run(self._get_metrics_sync)
        return {
            "stored_reports_count": count,
            "stored_reports_oldest_timestamp": oldest or 0.0,
            "dead_letter_count": dead,
            "dead_letters_ever": ever,
        }

    def get_metrics(self) -> dict[str, Any]:
        """Get current metrics for the reporter.

        Returns:
            Dictionary of reporter metrics
        """
        metrics = self.metrics.copy()
        metrics["uptime"] = time.monotonic() - metrics["start_time"]
        metrics["current_batch_size"] = len(self.current_batch)
        metrics["report_interval"] = self.report_interval
        metrics["batch_size"] = self.batch_size

        # Left out when the store cannot be read: 0 would say that nothing is held.
        try:
            metrics.update(self.stored_figures())
        # swallowed-exceptions: logged where it is raised
        except StorageUnavailableError:
            pass
        # swallowed-exceptions: metrics are best-effort; a locked database must not break the heartbeat
        except Exception:
            self.logger.warning("Failed to get stored reports metrics", exc_info=True)

        return metrics


def _halves(batch: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """`batch` cut in two, in order."""
    mid = len(batch) // 2
    return [batch[:mid], batch[mid:]]


def _encoded_report(payload: dict[str, Any]) -> bytes:
    """The report's body. A result JSON cannot carry is that result's fault, never
    the network's: retried as it is, it would hold back every result behind it. So
    each is fitted (`fit_result`, in place), after which any report encodes."""
    try:
        return json_body(payload)
    except TypeError, ValueError, RecursionError:
        for result in payload["checks"]:
            fit_result(result)
        return json_body(payload)


# Simplified function for backward compatibility
async def push_results(
    config: dict[str, Any], payload: list[dict[str, Any]], logger: logging.Logger
) -> bool:
    """Push results to the server (legacy function).

    Args:
        config: Configuration dictionary
        payload: List of check results
        logger: Logger instance

    Returns:
        True if the results were sent successfully, False otherwise
    """
    reporter = Reporter(config)
    await reporter.start()

    success = await reporter.send_batch(payload)

    await reporter.stop()
    return success
