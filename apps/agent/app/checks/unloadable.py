"""A check the agent cannot run as it is configured: it reports why.

The server's check list can hold a check this agent cannot build (a TCP target
with no port, a check type of a later release). Left out, it would read as
"unknown" for ever and alert nobody, so it runs at its own interval as a failed
result instead, until the server's list carries a check that loads.
"""

from collections.abc import Mapping
from typing import Any

from app.checks.base import BaseCheck
from app.shared.check_error import CheckFailureKind


class UnloadableCheck(BaseCheck):
    """Stands in for a check that did not load; every run is its failed result."""

    def __init__(
        self,
        server_check: Mapping[str, Any],
        *,
        interval: float,
        reason: str,
        error_type: CheckFailureKind,
    ) -> None:
        """
        Args:
            server_check: The check as the server sent it.
            interval: Seconds between its results.
            reason: The result's error. It holds no part of the target or the
                connection string, whose credentials it would carry to the server.
            error_type: What kind of failure it is.
        """
        super().__init__(
            {
                "check_id": server_check["id"],
                "name": str(server_check.get("display_name") or "unknown"),
                "check_type": server_check["check_type"],
                "target": str(server_check.get("target") or ""),
                "interval": interval,
                # The same answer however often it is asked: tried once a run.
                "retry_attempts": 0,
            }
        )
        self.reason = reason
        self.error_type = error_type

    async def run(self) -> dict[str, Any]:
        """The failed result that says why the check does not run."""
        return self.create_result(
            success=False, error=self.reason, error_type=self.error_type
        )
