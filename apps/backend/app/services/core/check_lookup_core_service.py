"""The addresses of many checks, looked up before their writer holds anything.

A name is looked up by a resolver somebody else runs, so it can take any time. A writer
of many checks holds its agent's check names, and its agent's row against a pause or a
revoke, for its whole run: it reads what it will ask first (`import_endpoints`,
`create_endpoints_of`), has it looked up (`look_up`), then takes its locks and gives each
check's judgement what was found. An address nobody foresaw (a check changed meanwhile)
is looked up as its check is judged.
"""

import asyncio
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.check_target_validator import (
    CheckTargetBlockedError,
    validate_check_target,
)
from app.core.exceptions import SlowNamesException
from app.core.telemetry import record_exception_in_span, spanned
from app.models.check_model import Check
from app.schemas.check_schema import (
    BulkCheckCreateRequest,
    CheckCreate,
    CheckUpdate,
)
from app.schemas.import_export_schema import CheckExport
from app.services.core._check_bulk_request import bulk_check_create, classify_bulk_url
from app.services.core._check_endpoints import (
    Endpoint,
    Vetted,
    create_endpoints,
    update_endpoints,
)
from app.services.core.settings_core_service import SettingsCoreService

# How long a request looks up the names of many checks, all told: a proxy gives it about
# a minute, and the checks are yet to be made.
LOOKUPS_SECONDS = 15.0
_AT_ONCE = 32


class CheckLookupCoreService:
    """Say what many checks will connect to, and have it looked up."""

    @staticmethod
    @spanned()
    async def look_up(
        db: AsyncSession, endpoints: Iterable[Endpoint], *, in_request: bool
    ) -> Vetted:
        """Each of `endpoints` with why the SSRF settings let no check connect to it, or
        None. They are looked up at once, on threads of this call's own: a look-up cannot be
        stopped, so one given up on keeps its thread, and holds up no other call.

        Raises:
            SlowNamesException: `in_request`, and they took longer than LOOKUPS_SECONDS
                together. A maintenance job waits for them all.
        """
        asked = list(dict.fromkeys(endpoints))
        if not asked:
            return {}
        protection = await SettingsCoreService.get_network_protection(db)
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(_AT_ONCE, thread_name_prefix="many-checks-lookup")
        try:
            async with asyncio.timeout(LOOKUPS_SECONDS if in_request else None):
                refusals = await asyncio.gather(
                    *(
                        loop.run_in_executor(
                            pool,
                            partial(
                                validate_check_target,
                                address,
                                block_cloud_metadata=protection.block_cloud_metadata,
                                block_private_networks=protection.block_private_networks,
                                database=driver_reads,
                            ),
                        )
                        for address, driver_reads in asked
                    ),
                    return_exceptions=True,
                )
        except TimeoutError as exc:
            record_exception_in_span(exc)
            raise SlowNamesException(
                "The hosts' names took too long to look up, and no check was made. Send "
                "fewer at once, or addresses in place of the names"
            ) from None
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        vetted: dict[Endpoint, str | None] = {}
        for endpoint, refusal in zip(asked, refusals, strict=True):
            if isinstance(refusal, BaseException) and not isinstance(
                refusal, CheckTargetBlockedError
            ):
                raise refusal
            vetted[endpoint] = refusal.message if refusal else None
        return vetted

    @staticmethod
    def create_endpoints_of[T](
        items: Iterable[T], as_create: Callable[[T], CheckCreate]
    ) -> set[Endpoint]:
        """The addresses of the checks `as_create` makes of `items`."""
        found: set[Endpoint] = set()
        for item in items:
            # swallowed-exceptions: an item no check can be made of asks for no address; its writer tells of it when it comes to it
            try:
                found.update(create_endpoints(as_create(item)))
            except Exception:
                continue
        return found

    @staticmethod
    def bulk_create(request: BulkCheckCreateRequest) -> CheckCreate:
        """The check a bulk create makes of `request`, whatever it will be called."""
        check_type, url, _ = classify_bulk_url(request.url.strip())
        return bulk_check_create(request, check_type, url, "unnamed")

    @staticmethod
    def import_endpoints(
        entries: Sequence[Mapping[str, Any]],
        stored: Mapping[str, Check],
        *,
        overwrite: bool,
    ) -> set[Endpoint]:
        """The addresses an import of `entries` judges on an agent whose checks are `stored`,
        by name: all those of a check it makes, and those it changes of one it replaces."""
        found: set[Endpoint] = set()
        seen: set[str] = set()
        for raw in entries:
            # swallowed-exceptions: an entry that cannot be read asks for no address; the import's loop reports it as that entry's error when it reads it again
            try:
                entry = CheckExport.model_validate(raw)
                check = stored.get(entry.name)
                # A name met again replaces what the entry before it made.
                if check is None or (overwrite and entry.name in seen):
                    found.update(create_endpoints(entry.as_create()))
                elif overwrite:
                    changes = CheckUpdate.model_validate(
                        entry.with_kept(check).settings(named_only=True)
                    )
                    found.update(
                        update_endpoints(check, changes.model_dump(exclude_unset=True))
                    )
                seen.add(entry.name)
            except Exception:
                continue
        return found
