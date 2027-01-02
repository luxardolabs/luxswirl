"""
Agent result processing and artifact management.

Handles processing check results from the queue including:
- Batching results for efficient reporting
- Uploading artifacts for synthetic checks
- Logging check results
- Coordinating result and artifact uploads
"""

import asyncio
import base64
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx

from app.agent import server_api
from app.agent.http_client import is_servers_error, server_client
from app.agent.reporter import Reporter
from app.core.telemetry import create_client_span
from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.result_processor")

# The largest artifact (a synthetic check's screenshot or trace) the agent
# uploads, in bytes of the artifact itself. Sent base64-encoded in JSON, an
# artifact this size fits the 10 MiB body limit of the documented nginx proxy
# (`client_max_body_size 10M`), which refuses a larger upload with 413.
ARTIFACT_MAX_BYTES = 7 * 1024 * 1024

# The seconds before each further try at an artifact the server answered busy: another
# write held the agent (503) or the check (409). Few and short, and the same few for all
# the artifacts of a result, since the results that come meanwhile wait for them.
BUSY_RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0)


def _is_busy(response: httpx.Response) -> bool:
    """Whether the server itself answered that another write held what it needs."""
    return response.status_code in (409, 503) and is_servers_error(response)


class ResultProcessor:
    """Manages processing of check results and artifact uploads."""

    def __init__(
        self,
        config: dict[str, Any],
        reporter: Reporter,
        result_queue: asyncio.Queue[dict[str, Any]],
        result_queue_timeout: float = 1.0,
        result_processor_retry_delay: float = 1.0,
    ):
        """
        Initialize result processor.

        Args:
            config: Agent configuration
            reporter: Reporter instance for batching results
            result_queue: Queue containing check results
            result_queue_timeout: Timeout for queue.get() in seconds
            result_processor_retry_delay: Delay between retries on errors
        """
        self.config = config
        self.reporter = reporter
        self.result_queue = result_queue
        self.result_queue_timeout = result_queue_timeout
        self.result_processor_retry_delay = result_processor_retry_delay
        self.logger = logger

        # Control flag (set by parent)
        self.running = False

    async def process_results(self) -> None:
        """Process and report results from the queue."""
        self.logger.info("Starting result processor")
        last_stats_time = time.time()

        try:
            # Start the reporter
            await self.reporter.start()

            while self.running:
                try:
                    # Get a result with timeout
                    try:
                        result = await asyncio.wait_for(
                            self.result_queue.get(), timeout=self.result_queue_timeout
                        )
                    except TimeoutError:
                        # No results available, check if we should continue
                        if self._stopped():
                            break

                        # Periodically log stats (DEBUG — pure heartbeat noise at INFO)
                        current_time = time.time()
                        if current_time - last_stats_time > 30:
                            self.logger.debug(
                                "Queue stats",
                                extra={
                                    "queue_size": self.result_queue.qsize(),
                                    "reporter_batch": len(self.reporter.current_batch),
                                },
                            )
                            last_stats_time = current_time

                        continue

                    # Per-result outcome — DEBUG. At hundreds of checks/min this floods INFO.
                    status = "PASS" if result["success"] else "FAIL"
                    self.logger.debug(
                        "Check result",
                        extra={
                            "check_name": result.get("display_name", "unknown"),
                            "status": status,
                            "latency_ms": result.get("latency_ms"),
                            "error": result.get("error"),
                        },
                    )

                    # For synthetic checks with artifacts, send result immediately and wait
                    # Otherwise use normal batching
                    artifacts = result.get("artifacts")
                    if artifacts:
                        # Remove artifacts from result before sending (can't serialize binary data)
                        result_without_artifacts = {
                            k: v for k, v in result.items() if k != "artifacts"
                        }
                        # Add to batch
                        await self.reporter.add_result(result_without_artifacts)
                        # Force immediate flush to ensure result is in DB before artifact upload
                        await self.reporter.flush()
                        # Small delay to ensure DB commit completes
                        await asyncio.sleep(0.5)
                        # Upload artifacts AFTER result is in database
                        await self.upload_artifacts(result)
                    else:
                        # Normal flow: just add to batch (no artifacts to wait for)
                        await self.reporter.add_result(result)

                    # Mark as done
                    self.result_queue.task_done()

                except asyncio.CancelledError:
                    break
                except Exception:
                    self.logger.exception("Error processing result")
                    if self._stopped():
                        break
                    await asyncio.sleep(self.result_processor_retry_delay)
        # swallowed-exceptions: one malformed result must not stop the processor draining the queue
        except Exception:
            self.logger.exception("Unhandled exception in result processor")

        self.logger.info("Result processor stopped")

    async def upload_artifacts(self, result: dict[str, Any]) -> None:
        """
        Upload artifacts from synthetic checks to server.

        Args:
            result: Check result dictionary that may contain artifacts

        This method extracts artifacts from the result and uploads them
        to the server via the artifacts API endpoint.

        IMPORTANT: This method ALWAYS removes artifacts from the result,
        regardless of upload success/failure, to prevent JSON serialization errors.
        """
        # Check if result has artifacts
        artifacts = result.get("artifacts")
        if not artifacts:
            return

        # IMPORTANT: Use try/finally to ensure artifacts are ALWAYS removed
        try:
            artifact_url = server_api.artifacts_url(self.config)
            auth_key = self.config.get("auth_key")

            # Prepare headers
            headers = {}
            if auth_key:
                headers["Authorization"] = f"Bearer {auth_key}"

            check_id = result.get("check_id")
            check_result_id = result.get(
                "result_id"
            )  # UUID generated before check execution
            timestamp: float = result.get("timestamp", time.time())
            check_result_timestamp = datetime.fromtimestamp(timestamp, UTC).isoformat()

            # Upload each artifact
            waits = iter(BUSY_RETRY_DELAYS)
            for artifact in artifacts:
                if len(artifact["data"]) > ARTIFACT_MAX_BYTES:
                    # The proxy refuses it: encoding and sending it would only
                    # hold the whole artifact in memory twice more.
                    self.logger.warning(
                        "Artifact too large to upload, not sent",
                        extra={
                            "artifact_filename": artifact["filename"],
                            "size_bytes": len(artifact["data"]),
                            "max_bytes": ARTIFACT_MAX_BYTES,
                        },
                    )
                    continue
                try:
                    # Base64 encode binary data for JSON transmission
                    data_base64 = base64.b64encode(artifact["data"]).decode("utf-8")

                    # Prepare artifact data
                    artifact_data = {
                        "agent_id": str(self.config.get("agent_id")),
                        "check_id": check_id,
                        "check_result_id": check_result_id,
                        "check_result_timestamp": check_result_timestamp,
                        "artifact_type": artifact["type"],
                        "content_type": artifact["content_type"],
                        "filename": artifact["filename"],
                        "data_base64": data_base64,
                    }

                    # Upload to server
                    response = await self._post_artifact(
                        artifact_url, artifact_data, headers, waits
                    )

                    if response.status_code == 201:
                        self.logger.info(
                            "Uploaded artifact",
                            extra={
                                "artifact_filename": artifact["filename"],
                                "size_bytes": artifact["size_bytes"],
                                "artifact_type": artifact["type"],
                            },
                        )
                    else:
                        self.logger.error(
                            "Failed to upload artifact",
                            extra={
                                "artifact_filename": artifact["filename"],
                                "status_code": response.status_code,
                                "response_text": response.text,
                            },
                        )
                        if _is_busy(response):
                            # Each other one would be held up as long.
                            break

                # swallowed-exceptions: one malformed result must not stop the processor draining the queue
                except Exception:
                    # Log but continue with other artifacts
                    self.logger.exception(
                        "Exception uploading artifact",
                        extra={
                            "artifact_filename": artifact.get("filename", "unknown"),
                        },
                    )
        # swallowed-exceptions: one malformed result must not stop the processor draining the queue
        except Exception:
            # Log outer exception but ensure artifacts are still removed
            self.logger.exception("Error in artifact upload process")

        finally:
            # ALWAYS remove artifacts from result to avoid sending them in the batch report
            # This must happen regardless of upload success/failure
            had_artifacts = "artifacts" in result
            result.pop("artifacts", None)
            if had_artifacts:
                self.logger.debug(
                    "Removed artifacts from result",
                    extra={"display_name": result.get("display_name", "unknown")},
                )

    async def _post_artifact(
        self,
        url: str,
        artifact: dict[str, Any],
        headers: dict[str, str],
        waits: Iterator[float],
    ) -> httpx.Response:
        """Send an artifact, again after each of `waits` while the server answers that
        it is busy; not while the agent stops. The last answer."""
        while True:
            with create_client_span("ResultProcessor", "post_artifact"):
                response = await server_client().post(
                    url, json=artifact, headers=headers
                )
            if not _is_busy(response) or self._stopped():
                return response
            delay = next(waits, None)
            if delay is None:
                return response
            await asyncio.sleep(delay)

    def start(self) -> None:
        """Start the result processor."""
        self.running = True

    def stop(self) -> None:
        """Stop the result processor."""
        self.running = False

    def _stopped(self) -> bool:
        """True once stop() has run.

        Re-read after every await: stop() runs on another task, so the flag can
        change while this one is suspended. A method call, not the bare attribute,
        so a type checker does not carry a `while self.running` narrowing across
        the await and call the exit branch unreachable.
        """
        return not self.running
