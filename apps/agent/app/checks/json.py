"""
JSON Check Module - Implements HTTP checks with JSON response validation.

Uses JSONata (jsonata.org) for JSON path queries, providing full Uptime Kuma compatibility.
"""

import time
from dataclasses import replace
from typing import Any
from urllib.parse import urlparse

import httpx

from app.agent.http_client import client_for
from app.checks._accepted_status import accepted_statuses
from app.checks._answer_process import answer
from app.checks._answer_query import JsonQuestion
from app.checks._answered import answered
from app.checks._configured_assertions import configured_assertions
from app.checks._kept_answer import kept_answer
from app.checks._lookups import LookupTimeoutError
from app.checks._process_limit import NoProcessError
from app.checks._request import RequestSettings
from app.checks._request_error import INVALID_URL, request_error_type
from app.checks._ssrf_http import ResponseTooLargeError, ssrf_guarded_send
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.check_error import CheckFailureKind
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

logger = get_logger("luxswirl.agent.checks.json")


class JSONCheck(BaseCheck):
    """Check for HTTP/HTTPS endpoints with JSON response validation."""

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate JSON-specific configuration.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing or invalid
        """
        super().validate_config(config)

        # Check that target is a valid URL
        target = config.get("target", "")
        if not target.startswith(("http://", "https://")):
            raise CheckConfigError(
                "JSON check target must start with http:// or https://"
            )
        accepted_statuses(config)
        RequestSettings.read(config)

        if configured_assertions(config) and not (
            {"json_path", "expected_value"} & config.keys()
        ):
            return

        # Check for JSON path
        if "json_path" not in config:
            raise CheckConfigError(
                f"JSON check {config.get('name')} must have a 'json_path'"
            )

        # Check for expected value
        if "expected_value" not in config:
            raise CheckConfigError(
                f"JSON check {config.get('name')} must have an 'expected_value'"
            )

    async def run(self) -> dict[str, Any]:
        """Execute the JSON health check.

        What an http check reports of its answer, its certificate among it, this one
        does too, once the query is answered.

        Returns:
            A dictionary containing the check result

        Raises:
            TimeoutError: The query had no answer within `timeout`. The executor
                reports it as it does every check that runs out of time.
        """
        # The run's own deadline: the executor gives the whole run `timeout`.
        deadline = time.monotonic() + self.config.get("timeout", 3)
        cfg = self.config
        target = cfg["target"]
        method = cfg.get("method", "GET")
        timeout = cfg.get("timeout", 3)
        retries = cfg.get("retries", 1)
        accepted = accepted_statuses(cfg)

        sending = RequestSettings.read(cfg)
        # Set content type to application/json if not specified
        if "content-type" not in {name.lower() for name in sending.headers}:
            sending = replace(
                sending,
                headers={**sending.headers, "Content-Type": "application/json"},
            )

        # A port out of range would reach the connect as an OverflowError;
        # reading it here raises ValueError instead.
        try:
            parsed = urlparse(target)
            _ = parsed.port
        # The parser's message quotes what it read as a port, which can be the start
        # of a password holding a `/`, `?` or `#`.
        except ValueError:
            return self.create_result(
                success=False,
                latency_ms=None,
                error=INVALID_URL,
                error_type=CheckFailureKind.INVALID_CONFIG,
            )

        http_response: httpx.Response | None = None
        last_error: Exception | None = None

        # Attempt the request with retries
        for _attempt in range(retries):
            try:
                client = client_for(sending)
                start_time = self.start_timer()

                # SSRF: validate the resolved IP at fetch time on the initial
                # URL and every redirect hop (blocks 3xx/rebind to metadata).
                http_response = await ssrf_guarded_send(
                    client,
                    method,
                    target,
                    sending=sending,
                    follow_redirects=cfg.get("follow_redirects", True),
                    timeout=timeout,
                )

                latency = self.stop_timer(start_time)

                # If we got a response, break out of retry loop
                break

            except CheckConfigError:
                # Said as the check's configuration being wrong, once in the log.
                raise
            except LookupTimeoutError as e:
                # Named, and not retried: a retry would wait on the same lookup.
                return self.create_result(
                    success=False,
                    latency_ms=None,
                    error=str(e),
                    error_type=CheckFailureKind.NAME_UNRESOLVED,
                )
            except ResponseTooLargeError as e:
                # Not retried: a retry would read as much again.
                return self.create_result(
                    success=False,
                    latency_ms=None,
                    error=str(e),
                    error_type=request_error_type(e),
                )
            except (
                httpx.RequestError,
                SsrfBlockedError,
                # A target httpx refuses: a character a URL cannot hold (a
                # pasted newline or tab), a host name IDNA forbids or cannot
                # encode.
                httpx.InvalidURL,
                UnicodeError,
            ) as e:
                last_error = e
                continue
            # swallowed-exceptions: the failure is the check's result, sent to the
            # server; its traceback goes to DEBUG so a failure that recurs every
            # interval cannot flood the log.
            except Exception as e:
                logger.debug(
                    "JSON check hit an unexpected error",
                    exc_info=True,
                    extra={"check_name": self.name},
                )
                last_error = e
                continue

        # If we have no response after all retries, return failure
        if http_response is None:
            if isinstance(last_error, NoProcessError):
                error_message = str(last_error)
            elif last_error:
                error_message = f"Failed after {retries} attempts: {last_error}"
            else:
                error_message = "Unknown error"
            return self.create_result(
                success=False,
                latency_ms=None,
                error=error_message,
                error_type=request_error_type(last_error),
            )

        # Check status code first
        if not accepted.allows(http_response.status_code):
            return self.create_result(
                success=False,
                latency_ms=latency,
                error=accepted.refusal(http_response.status_code),
                error_type=CheckFailureKind.HTTP_STATUS,
                **await answered(
                    http_response,
                    sending,
                    target,
                    latency=latency,
                    timeout=timeout,
                    deadline=deadline,
                ),
                **kept_answer(cfg, http_response),
            )

        verdict = await answer(
            http_response.content,
            JsonQuestion(
                path=cfg.get("json_path"),
                expected=cfg.get("expected_value"),
                # equals, contains, regex, gt, lt, etc.
                comparison=cfg.get("comparison_type", "equals"),
                seconds=deadline - time.monotonic(),
                assertions=configured_assertions(cfg),
            ),
            host=parsed.hostname or "",
        )
        return self.create_result(
            success=verdict.success,
            latency_ms=latency,
            error=verdict.error,
            error_type=verdict.failure and CheckFailureKind(verdict.failure),
            **await answered(
                http_response,
                sending,
                target,
                latency=latency,
                timeout=timeout,
                deadline=deadline,
            ),
            **({} if verdict.success else kept_answer(cfg, http_response)),
        )
