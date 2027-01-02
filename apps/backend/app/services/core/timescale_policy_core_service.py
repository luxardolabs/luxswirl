"""
TimescaleDB's policies - whether the ones on LuxSwirl's tables do their work.

They run inside the database: they delete old results, compress what is a week old and
keep the hourly and daily figures up to date. When they fail, only the database's own log
says so, while the disk may fill up. `PlatformHealthCoreService` tells of it from here, and
Database Health shows each.
"""

from collections.abc import Sequence
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.telemetry import spanned
from app.crud.timescale_policy_crud import TimescalePolicyCRUD
from app.crud.timescale_update_crud import TimescaleUpdateCRUD, TimescaleVersions
from app.schemas.timescale_policy_schema import FailingPolicy, PolicyTrouble
from app.services.core.timescale_update_core_service import is_older

# How often in a row one fails before it is no passing trouble, as a scheduler job.
POLICY_FAILURES = 3
# One that did not get a lock tries again after 5 minutes, 10 more, 15 more and so on: it
# has met a backup, which is no trouble until it lasts longer than one does.
LOCK_LASTS = timedelta(hours=3)
# The most failures of one policy that are counted.
MOST_COUNTED = 1000

# One can fail after its work, or part of it, was done: TimescaleDB commits as it goes.
RETENTION = "policy_retention"
COMPRESSION = "policy_compression"
REFRESH = "policy_refresh_continuous_aggregate"
_LEFT_UNDONE = {
    RETENTION: "old {} may not be deleted",
    COMPRESSION: "{} may not be compressed",
    REFRESH: "the {} may not be up to date",
}
# The tables and aggregates `init_timescale` gives a policy, by what they hold.
_HOLDS = {
    "check_results": "check results",
    "agent_metrics": "agent metrics",
    "check_artifacts": "artifacts",
    "check_results_5min": "5-minute figures",
    "check_results_hourly": "hourly figures",
    "check_results_daily": "daily figures",
}
_GUIDE = 'docs/deployment/server.md, "TimescaleDB\'s version"'


def _listed(names: Sequence[str]) -> str:
    return " and ".join([*([", ".join(names[:-1])] if names[:-1] else []), names[-1]])


def _stops(policies: Sequence[FailingPolicy]) -> str:
    """What the policies may leave undone, in words."""
    parts = []
    for proc, words in _LEFT_UNDONE.items():
        of = [name for name in _HOLDS if (proc, name) in _keys(policies)]
        if of:
            parts.append(words.format(_listed([_HOLDS[name] for name in of])))
    said = "; ".join(parts)
    grows = any(policy.proc != REFRESH for policy in policies)
    return said[0].upper() + said[1:] + (". The disk can fill up" if grows else "")


def _keys(policies: Sequence[FailingPolicy]) -> set[tuple[str, str]]:
    return {(policy.proc, policy.relation) for policy in policies}


def _remedy(has: TimescaleVersions | None) -> str:
    if has is not None and is_older(has.installed, has.available):
        return (
            f"The database's TimescaleDB is still {has.installed}, and its server has "
            f"{has.available}: run ./setup.sh, which makes a backup and updates it. "
            f"Without setup.sh: {_GUIDE}"
        )
    return (
        "Database Health shows each one's error, and the database's log says more: "
        "docker compose logs timescaledb"
    )


class TimescalePolicyCoreService:
    """Reads how TimescaleDB's policies go."""

    @staticmethod
    @spanned()
    async def trouble(db: AsyncSession) -> PolicyTrouble | None:
        """The policies that failed since they last succeeded; None where each works,
        and where the database has none or does not say."""
        if not await TimescalePolicyCRUD.can_be_read(db):
            return None
        failing = await TimescalePolicyCRUD.failing(
            db, tuple(_LEFT_UNDONE), tuple(_HOLDS), most=MOST_COUNTED
        )
        if not failing:
            return None
        often = [
            policy
            for policy in failing
            if policy.failures >= POLICY_FAILURES
            and (policy.lasted >= LOCK_LASTS or not policy.met_a_lock)
        ]
        told = often or failing
        return PolicyTrouble(
            policies=tuple(told),
            lasts=bool(often),
            since=min(policy.since for policy in told),
            stops=_stops(told),
            remedy=_remedy(await TimescaleUpdateCRUD.versions(db)),
        )
