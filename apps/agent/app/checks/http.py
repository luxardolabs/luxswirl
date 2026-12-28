"""
HTTP Check Module - Implements HTTP/HTTPS health checks.
"""

import time
from typing import Any
from urllib.parse import urlparse

import httpx

from app.agent.http_client import client_for
from app.checks._accepted_status import accepted_statuses
from app.checks._answer_process import answer
from app.checks._answer_query import PageQuestion, Verdict
from app.checks._answered import answered
from app.checks._charset import header_charset
from app.checks._configured_assertions import configured_assertions
from app.checks._kept_answer import kept_answer
from app.checks._lookups import LookupTimeoutError
from app.checks._process_limit import NoProcessError
from app.checks._request import RequestSettings
from app.checks._request_error import INVALID_URL, request_error_type
from app.checks._ssrf_http import ResponseTooLargeError, ssrf_guarded_send
from app.checks.base import BaseCheck, CheckConfigError
from app.shared.accepted_status import AcceptedStatuses
from app.shared.check_error import CheckFailureKind
from app.shared.logger import get_logger
from app.shared.ssrf import SsrfBlockedError

logger = get_logger("luxswirl.agent.checks.http")


class HTTPCheck(BaseCheck):
    """Check for HTTP/HTTPS endpoints."""

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate HTTP-specific configuration.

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
                "HTTP check target must start with http:// or https://"
            )
        accepted_statuses(config)
        configured_assertions(config)
        RequestSettings.read(config)

    async def run(self) -> dict[str, Any]:
        """Execute the HTTP health check.

        An HTTPS target that answered has its certificate read within what is left
        of the check's own time: a read that is late leaves the result without
        certificate details, never fails it.

        Returns:
            A dictionary containing the check result
        """
        # The run's own deadline: the executor gives the whole run `timeout`.
        deadline = time.monotonic() + self.config.get("timeout", 3)
        cfg = self.config
        target = cfg["target"]
        method = cfg.get("method", "GET")
        timeout = cfg.get("timeout", 3)
        retries = cfg.get("retries", 1)
        sending = RequestSettings.read(cfg)

        # Additional validation options
        validate_options = {
            "accepted": accepted_statuses(cfg),
            "header_checks": cfg.get("header_checks", {}),
            "max_response_time": cfg.get("max_response_time"),
        }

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

                # SSRF: validate the resolved IP at fetch time — on the initial
                # URL AND every redirect hop — so a create→fetch DNS rebind or a
                # 3xx to 169.254.169.254 can't reach the cloud metadata endpoint.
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
                    "HTTP check hit an unexpected error",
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

        assertions = configured_assertions(cfg)
        judged: Verdict | None = None
        if assertions:
            judged = await answer(
                http_response.content,
                PageQuestion(
                    assertions=assertions,
                    charset=header_charset(http_response),
                    seconds=deadline - time.monotonic(),
                ),
                host=parsed.hostname or "",
            )

        # Validate response
        validation_result = self._validate_response(
            http_response, validate_options, latency, judged
        )

        return self.create_result(
            success=validation_result["success"],
            latency_ms=latency,
            error=validation_result.get("error"),
            error_type=validation_result.get("error_type"),
            **await answered(
                http_response,
                sending,
                target,
                latency=latency,
                timeout=timeout,
                deadline=deadline,
            ),
            **({} if validation_result["success"] else kept_answer(cfg, http_response)),
        )

    def _validate_response(
        self,
        response: httpx.Response,
        options: dict[str, Any],
        latency: float,
        judged: Verdict | None,
    ) -> dict[str, Any]:
        """Validate the HTTP response against the expected criteria.

        Args:
            response: The HTTP response object
            options: Validation options dictionary
            latency: The response latency in milliseconds
            judged: The verdict on the assertions; None when there are none

        Returns:
            A dictionary with success status, and on a failure its error message
            and the kind of its first failed criterion as `error_type`
        """
        result: dict[str, Any] = {"success": True}
        errors: list[str] = []
        kinds: list[CheckFailureKind] = []

        # Check status code
        accepted: AcceptedStatuses = options["accepted"]
        if not accepted.allows(response.status_code):
            errors.append(accepted.refusal(response.status_code))
            kinds.append(CheckFailureKind.HTTP_STATUS)

        # Check response time if max is specified
        max_time = options.get("max_response_time")
        if max_time and latency > max_time:
            errors.append(f"Response time {latency}ms > maximum {max_time}ms")
            kinds.append(CheckFailureKind.SLOW_RESPONSE)

        # What the assertions, if there are any, found
        if judged and judged.failure:
            errors.append(judged.error or "An assertion does not hold")
            kinds.append(CheckFailureKind(judged.failure))

        # Check for required headers
        header_checks = options.get("header_checks", {})
        for header, expected_value in header_checks.items():
            if header.lower() not in {h.lower() for h in response.headers}:
                errors.append(f"Required header missing: {header}")
                kinds.append(CheckFailureKind.CONTENT_MISMATCH)
            else:
                actual_value = response.headers.get(header)
                if actual_value != expected_value:
                    errors.append(
                        f"Header {header}: {actual_value} != expected {expected_value}"
                    )
                    kinds.append(CheckFailureKind.CONTENT_MISMATCH)

        # If we have any errors, the check fails
        if errors:
            result["success"] = False
            result["error"] = "; ".join(errors)
            result["error_type"] = kinds[0]

        return result
