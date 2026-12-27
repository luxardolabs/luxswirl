"""
Base Check Module - Defines the interface for all health checks in LuxSwirl.
"""

import time
from abc import ABC, abstractmethod
from typing import Any

from app.shared.check_error import CheckFailureKind, result_error_fields


class CheckConfigError(ValueError):
    """The check's configuration cannot be used: a host name no resolver can
    encode, a port that is not a number. The run fails with this as its error,
    and the agent logs it once rather than on every interval."""


class BaseCheck(ABC):
    """Base abstract class that all health checks must inherit from."""

    def __init__(self, config: dict[str, Any]):
        """Initialize a check with its configuration.

        Args:
            config: The check configuration dictionary

        Raises:
            CheckConfigError: If required configuration fields are missing
        """
        self.validate_config(config)

        self.check_id = config.get("check_id")  # UUID from server
        self.name = config.get("name", "unnamed_check")  # For logging
        self.config = config
        self.last_run_time: float | None = None
        self.last_result: dict[str, Any] | None = None

    def validate_config(self, config: dict[str, Any]) -> None:
        """Validate the check configuration.

        A refusal's message is the check's reported error, so it never quotes the
        target or the connection string: either can hold a credential.

        Args:
            config: The check configuration to validate

        Raises:
            CheckConfigError: If required configuration fields are missing
        """
        if "check_id" not in config:
            raise CheckConfigError("Check configuration must include a 'check_id'")

        if "target" not in config:
            raise CheckConfigError(
                f"Check {config.get('name', 'unknown')} must have a 'target'"
            )

        if "check_type" not in config:
            raise CheckConfigError(
                f"Check {config.get('name', 'unknown')} must have a 'check_type'"
            )

    @abstractmethod
    async def run(self) -> dict[str, Any]:
        """Execute the health check.

        This method must be implemented by all check classes. It should execute
        the actual health check logic and return a result dictionary.

        Returns:
            A dictionary containing at minimum:
                - check_id: The UUID of the check
                - display_name: The name of the check (for logging)
                - check_type: The type of check
                - target: The target that was checked
                - success: Boolean indicating success or failure
                - latency_ms: The check latency in milliseconds (or None)
        """

    def why_cut_off(self) -> str | None:
        """What kept a run just cut off at its timeout from its result, when that was
        the agent having no process for it; None when it was the target's time."""
        return None

    def start_timer(self) -> float:
        """Start a timer for measuring check latency.

        Returns:
            The start time as a floating point value
        """
        return time.perf_counter()

    def stop_timer(self, start_time: float) -> float:
        """Stop the timer and calculate latency.

        Args:
            start_time: The start time from start_timer()

        Returns:
            The latency in milliseconds, rounded to 2 decimal places
        """
        latency = time.perf_counter() - start_time
        return round(latency * 1000, 2)  # Convert to ms and round

    def create_result(
        self,
        success: bool,
        latency_ms: float | None = None,
        error: str | None = None,
        error_type: CheckFailureKind | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Create a standardized result dictionary.

        Args:
            success: Whether the check was successful
            latency_ms: The latency in milliseconds, if available
            error: An error message, if applicable
            error_type: What kind of failure it is, sent beside the error so a
                reader the error's text is kept from is shown the kind
            **kwargs: Additional fields to include in the result

        Returns:
            A dictionary with the check result
        """
        result = {
            "check_id": str(self.check_id),  # UUID as string
            "display_name": self.name,  # For logging only
            "check_type": self.config["check_type"],
            "target": self.config["target"],
            "success": success,
            "latency_ms": latency_ms,
        }

        # A success carries no error: one a failed attempt left before a retry
        # succeeded would reach readers with no kind to show them instead.
        if error and not success:
            result["error"] = error
        if not success:
            result.update(result_error_fields(error_type))

        # Add any additional fields
        result.update(kwargs)

        # Store the result
        self.last_result = result
        self.last_run_time = time.time()

        return result
