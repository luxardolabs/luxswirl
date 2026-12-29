"""How the bulk routes that queue a job document a dry run: 202 with the job as ever,
and 200 with what the call would do when the body asks for `dry_run`."""

from typing import Any

from app.schemas.admin_check_schema import BulkCheckResult
from app.schemas.envelope_schema import DataResponse
from app.schemas.maintenance_job_schema import MaintenanceJobResponse

# Each status by its own body: the route's response model holds the two.
DRY_RUN_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "model": DataResponse[BulkCheckResult],
        "description": "With `dry_run`: what the call would do. Nothing was changed "
        "or queued",
    },
    202: {"model": DataResponse[MaintenanceJobResponse]},
}
