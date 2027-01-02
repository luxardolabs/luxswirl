"""
Heartbeat groups - one key for the jobs of many machines, and a heartbeat for each name.

A job calls `<key>/<name>`. The key can do two things: call a heartbeat of its group,
and, when the call asks for it (`?create=1`), make the one it names, up to the group's
limit. It never reads, changes, moves or deletes one, and never touches one outside the
group. What a call does to a heartbeat is `HeartbeatCoreService.take_call`, as for one
called at its own address.

A call holds the group's row together with other calls, so a key that was revoked or
replaced lets in nothing once that is committed. One that makes a heartbeat holds it
alone among those that make one: two first calls of a name make one heartbeat, and none
passes the limit.
"""

from collections.abc import Mapping, Sequence
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.datetime_utils import utc_now
from app.core.exceptions import (
    CheckBusyException,
    CheckNameTakenException,
    DuplicateResourceException,
    HeartbeatBusyException,
    HeartbeatGroupFullException,
    NotFoundException,
    ValidationException,
    value_error_message,
)
from app.core.heartbeat_call import HeartbeatCall
from app.core.heartbeat_group_key import (
    group_key_digest,
    is_ending,
    is_group_key,
    new_group_key,
)
from app.core.route_urls import route_path
from app.core.telemetry import record_exception_in_span, spanned
from app.crud.heartbeat_crud import HeartbeatCRUD
from app.crud.heartbeat_group_crud import HeartbeatGroupCRUD, MemberRow
from app.models.check_model import Check
from app.models.enum_model import CheckHealthStatus, UserRole
from app.models.heartbeat_group_model import HeartbeatGroup, HeartbeatGroupMember
from app.models.heartbeat_model import Heartbeat
from app.schemas.heartbeat_group_schema import (
    HeartbeatGroupCreate,
    HeartbeatGroupDefaults,
    HeartbeatGroupMemberResponse,
    HeartbeatGroupPage,
    HeartbeatGroupResponse,
    HeartbeatGroupSummary,
    HeartbeatGroupUpdate,
)
from app.schemas.heartbeat_schema import HeartbeatCreate
from app.schemas.pagination_schema import build_pagination
from app.services.core._heartbeat_due import require_when
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from app.shared.credential_mask import mask_credentials
from app.shared.logger import get_logger

logger = get_logger("luxswirl.services.heartbeat_group")


def _stands(row: MemberRow) -> CheckHealthStatus:
    """A heartbeat's health: what its last result said, while it is on."""
    if not row.enabled or row.last_success is None:
        return CheckHealthStatus.UNKNOWN
    return CheckHealthStatus.UP if row.last_success else CheckHealthStatus.DOWN


def _masked(keywords: list[str] | None) -> list[str] | None:
    return keywords and [mask_credentials(word) or "" for word in keywords]


class HeartbeatGroupCoreService:
    """Makes and changes groups, and takes the calls of their jobs."""

    # ── What people do ───────────────────────────────────────────────────────

    @staticmethod
    def _parent(group: HeartbeatGroup) -> UUID | None:
        """The check a new heartbeat of the group was set to depend on."""
        return HeartbeatGroupDefaults.stored(group.defaults).depends_on_check_id

    @staticmethod
    @spanned()
    async def _parents_there(
        db: AsyncSession, groups: Sequence[HeartbeatGroup]
    ) -> set[UUID]:
        parents = {HeartbeatGroupCoreService._parent(group) for group in groups}
        return await HeartbeatGroupCRUD.parents_there(
            db, [parent for parent in parents if parent is not None]
        )

    @staticmethod
    def _summary(
        group: HeartbeatGroup, count: int, role: UserRole, parents_there: set[UUID]
    ) -> dict[str, object]:
        """A group as `role` reads it. A check it names that is gone reads as none."""
        viewer = role == UserRole.VIEWER
        defaults = HeartbeatGroupDefaults.stored(group.defaults)
        parent = defaults.depends_on_check_id
        lost = parent is not None and parent not in parents_there
        if lost:
            defaults = defaults.model_copy(update={"depends_on_check_id": None})
        if viewer:
            defaults = defaults.model_copy(
                update={
                    "description": mask_credentials(defaults.description),
                    "must_contain": _masked(defaults.must_contain),
                    "must_not_contain": _masked(defaults.must_not_contain),
                }
            )
        return {
            "id": group.id,
            "name": group.name,
            "description": (
                mask_credentials(group.description) if viewer else group.description
            ),
            "defaults": defaults,
            "parent_deleted": lost,
            "max_heartbeats": group.max_heartbeats,
            "heartbeat_count": count,
            "has_key": group.key is not None,
            "key_set_at": group.key_set_at,
            "ping_path": (
                None
                if viewer or group.key is None
                else route_path("api.ping.store", token=group.key)
            ),
            "created_at": group.created_at,
            "updated_at": group.updated_at,
        }

    @staticmethod
    @spanned()
    async def list_groups(
        db: AsyncSession, role: UserRole, *, page: int, per_page: int
    ) -> HeartbeatGroupPage:
        """One page of groups, by name."""
        page = max(1, page)
        groups, total = await HeartbeatGroupCRUD.list_page(
            db, skip=(page - 1) * per_page, limit=per_page
        )
        counts = await HeartbeatGroupCRUD.counts(db, [group.id for group in groups])
        there = await HeartbeatGroupCoreService._parents_there(db, groups)
        return HeartbeatGroupPage.of(
            [
                HeartbeatGroupSummary.model_validate(
                    HeartbeatGroupCoreService._summary(
                        group, counts.get(group.id, 0), role, there
                    )
                )
                for group in groups
            ],
            build_pagination(page=page, per_page=per_page, total=total),
        )

    @staticmethod
    @spanned(ids=("group_id",))
    async def get_group(
        db: AsyncSession, role: UserRole, group_id: UUID
    ) -> HeartbeatGroupResponse:
        """A group and its heartbeats.

        Raises:
            NotFoundException: No group has this id.
        """
        group = await HeartbeatGroupCRUD.get(db, group_id)
        if group is None:
            raise HeartbeatGroupCoreService._not_found(group_id)
        return await HeartbeatGroupCoreService._whole(db, role, group)

    @staticmethod
    @spanned()
    async def _whole(
        db: AsyncSession, role: UserRole, group: HeartbeatGroup
    ) -> HeartbeatGroupResponse:
        rows: Sequence[MemberRow] = await HeartbeatGroupCRUD.members(db, group.id)
        there = await HeartbeatGroupCoreService._parents_there(db, [group])
        return HeartbeatGroupResponse.model_validate(
            {
                **HeartbeatGroupCoreService._summary(group, len(rows), role, there),
                "heartbeats": [
                    HeartbeatGroupMemberResponse(
                        check_id=row.member.check_id,
                        called_as=row.member.called_as,
                        display_name=row.display_name,
                        enabled=row.enabled,
                        latest_status=_stands(row),
                        late=row.late and row.enabled,
                        last_call_at=row.last_call_at,
                        made_at=row.member.made_at,
                        made_from=(
                            None if role == UserRole.VIEWER else row.member.made_from
                        ),
                    )
                    for row in rows
                ],
            }
        )

    @staticmethod
    def _not_found(group_id: UUID) -> NotFoundException:
        return NotFoundException(f"Heartbeat group not found: {group_id}")

    @staticmethod
    def _give_key(group: HeartbeatGroup, key: str | None) -> None:
        group.key = key
        group.key_hash = group_key_digest(key) if key else None
        group.key_set_at = utc_now()

    @staticmethod
    @spanned()
    async def _stored_defaults(
        db: AsyncSession, defaults: HeartbeatGroupDefaults
    ) -> dict[str, object]:
        """The defaults as a row holds them.

        Raises:
            ValidationException: They could be no heartbeat's: of when it runs
                (`require_when`), or of the check it depends on.
        """
        require_when(defaults, utc_now())
        parent = defaults.depends_on_check_id
        if parent and not await HeartbeatGroupCRUD.parents_there(db, [parent]):
            raise ValidationException(
                f"A heartbeat cannot depend on {parent}: it is no check, or a heartbeat"
            )
        return defaults.model_dump(mode="json", exclude_none=True)

    @staticmethod
    @spanned()
    async def create_group(
        db: AsyncSession, role: UserRole, data: HeartbeatGroupCreate
    ) -> HeartbeatGroupResponse:
        """A new group and its key.

        Raises:
            DuplicateResourceException: Another has its name.
            ValidationException: See `_stored_defaults`.
        """
        group = HeartbeatGroup(
            name=data.name,
            description=data.description,
            defaults=await HeartbeatGroupCoreService._stored_defaults(
                db, data.defaults
            ),
            max_heartbeats=data.max_heartbeats,
        )
        HeartbeatGroupCoreService._give_key(group, new_group_key())
        await HeartbeatGroupCRUD.save(db, group)
        return await HeartbeatGroupCoreService._whole(db, role, group)

    @staticmethod
    @spanned(ids=("group_id",))
    async def update_group(
        db: AsyncSession, role: UserRole, group_id: UUID, data: HeartbeatGroupUpdate
    ) -> HeartbeatGroupResponse:
        """Change what `data` sends; no heartbeat it has already.

        Raises:
            NotFoundException: No group has this id.
            DuplicateResourceException: Another has the name.
            ValidationException: See `_stored_defaults`.
        """
        group = await HeartbeatGroupCoreService._held(db, group_id)
        sent = data.model_dump(exclude_unset=True, exclude={"defaults"})
        for field, value in sent.items():
            setattr(group, field, value)
        if data.defaults is not None:
            group.defaults = await HeartbeatGroupCoreService._stored_defaults(
                db, data.defaults
            )
        await HeartbeatGroupCRUD.save(db, group)
        return await HeartbeatGroupCoreService._whole(db, role, group)

    @staticmethod
    @spanned(ids=("group_id",))
    async def replace_key(
        db: AsyncSession, role: UserRole, group_id: UUID
    ) -> HeartbeatGroupResponse:
        """Give the group a new key: the old one is refused from then on.

        Raises:
            NotFoundException: No group has this id.
        """
        group = await HeartbeatGroupCoreService._held(db, group_id)
        HeartbeatGroupCoreService._give_key(group, new_group_key())
        await HeartbeatGroupCRUD.save(db, group)
        return await HeartbeatGroupCoreService._whole(db, role, group)

    @staticmethod
    @spanned(ids=("group_id",))
    async def revoke_key(
        db: AsyncSession, role: UserRole, group_id: UUID
    ) -> HeartbeatGroupResponse:
        """Refuse the group's key from now on, with none in its place.

        Raises:
            NotFoundException: No group has this id.
        """
        group = await HeartbeatGroupCoreService._held(db, group_id)
        if group.key is not None:
            HeartbeatGroupCoreService._give_key(group, None)
            await HeartbeatGroupCRUD.save(db, group)
        return await HeartbeatGroupCoreService._whole(db, role, group)

    @staticmethod
    @spanned(ids=("group_id",))
    async def delete_group(db: AsyncSession, group_id: UUID) -> int:
        """Delete the group and its key. Its heartbeats stay, each at an address of its
        own; how many they are.

        Raises:
            NotFoundException: No group has this id.
        """
        group = await HeartbeatGroupCoreService._held(db, group_id)
        kept = (await HeartbeatGroupCRUD.counts(db, [group_id])).get(group_id, 0)
        await HeartbeatGroupCRUD.delete(db, group)
        return kept

    @staticmethod
    @spanned(ids=("group_id",))
    async def _held(db: AsyncSession, group_id: UUID) -> HeartbeatGroup:
        group = await HeartbeatGroupCRUD.hold_to_change(db, group_id)
        if group is None:
            raise HeartbeatGroupCoreService._not_found(group_id)
        return group

    @staticmethod
    @spanned(ids=("check_id",))
    async def group_of(db: AsyncSession, check_id: UUID) -> dict[str, str] | None:
        """The name of the group a heartbeat is in, and what its key calls it; None for
        one in no group."""
        found = await HeartbeatGroupCRUD.group_of(db, check_id)
        if found is None:
            return None
        return {"name": found[0].name, "called_as": found[1]}

    # ── What a job does ──────────────────────────────────────────────────────

    @staticmethod
    @spanned()
    async def is_key(db: AsyncSession, key: str) -> bool:
        """Whether `key` is a group's."""
        return is_group_key(key) and await HeartbeatGroupCRUD.is_key(
            db, group_key_digest(key)
        )

    @staticmethod
    @spanned()
    async def take_call(
        db: AsyncSession,
        key: str,
        name: str,
        call: HeartbeatCall,
        *,
        create: bool,
        said: Mapping[str, str],
    ) -> bool | None:
        """Take a job's call by its group's key and its name; whether that made the
        heartbeat, with what the call `said` of it. None when the key is no group's.

        Raises:
            NotFoundException: The group has no heartbeat of this name, and the call
                does not ask for one.
            ValidationException: The name, or what was said, is not what a heartbeat
                takes.
            DuplicateResourceException: A heartbeat outside the group has the name.
            HeartbeatGroupFullException: The group holds its most.
            HeartbeatBusyException: The call was not taken: send it again.
        """
        group = await HeartbeatGroupCRUD.hold_by_key(db, group_key_digest(key))
        if group is None:
            return None
        found = await HeartbeatGroupCRUD.called(db, group.id, name)
        if found is not None and await HeartbeatCoreService.take_call(db, found, call):
            return False
        if not create:
            raise NotFoundException(
                "The group of this key has no heartbeat of this name. Add ?create=1 to "
                "the address, and the first call makes it"
            )
        await HeartbeatGroupCRUD.hold_to_make(db, group.id)
        found = await HeartbeatGroupCRUD.called(db, group.id, name)
        made = found is None
        if found is None:
            found = await HeartbeatGroupCoreService._make(
                db, group, name, said, call.source_address
            )
        if not await HeartbeatCoreService.take_call(db, found, call):
            raise HeartbeatBusyException()
        return made

    @staticmethod
    @spanned()
    async def _make(
        db: AsyncSession,
        group: HeartbeatGroup,
        name: str,
        said: Mapping[str, str],
        made_from: str | None,
    ) -> Heartbeat:
        """Make the group's heartbeat `name`, the group held (`take_call`)."""
        if is_ending(name):
            raise ValidationException(
                f"{name} is an ending of the address, not the name of a job: call "
                f"<key>/<name>/{name}"
            )
        held = (await HeartbeatGroupCRUD.counts(db, [group.id])).get(group.id, 0)
        if held >= group.max_heartbeats:
            raise HeartbeatGroupFullException(
                f"The group {group.name} holds {held} heartbeats, the most it may "
                f"({group.max_heartbeats}), so none was made for {name}. Delete one "
                "that is not needed, or raise the group's limit"
            )
        try:
            data = HeartbeatGroupDefaults.stored(group.defaults).named(name, said)
            require_when(data, utc_now())
        except ValidationException as e:
            record_exception_in_span(e)
            raise ValidationException(f"No heartbeat was made: {e.message}") from None
        except ValueError as e:
            record_exception_in_span(e)
            raise ValidationException(
                f"No heartbeat was made: {value_error_message(e)}"
            ) from None
        check = await HeartbeatGroupCoreService._create(db, data)
        now = utc_now()
        await HeartbeatGroupCRUD.add_member(
            db,
            HeartbeatGroupMember(
                check_id=check.id,
                group_id=group.id,
                called_as=name,
                made_at=now,
                made_from=made_from,
            ),
        )
        logger.info(
            "A group's key made a heartbeat",
            extra={
                "heartbeat_group_id": str(group.id),
                "check_id": str(check.id),
                "made_from": made_from,
            },
        )
        found = await HeartbeatCRUD.get(db, check.id)
        if found is None:
            raise HeartbeatBusyException()
        return found

    @staticmethod
    @spanned()
    async def _create(db: AsyncSession, data: HeartbeatCreate) -> Check:
        """The check of a new heartbeat. One that cannot depend on the check the group
        names (deleted since, or its chain as long as one may be) depends on none: the
        group's page says so, and a job's first call never fails for it."""
        try:
            async with db.begin_nested():
                check, _ = await HeartbeatCoreService.create(db, data)
        except CheckNameTakenException as exc:
            record_exception_in_span(exc)
            raise DuplicateResourceException(
                f"A heartbeat outside this group is called {data.display_name} already, "
                "so none was made: give the job another name"
            ) from None
        except CheckBusyException as exc:
            record_exception_in_span(exc)
            # As its own busy: a job's client sends a 503 again, and gives a 409 up.
            raise HeartbeatBusyException() from None
        except ValidationException as refused:
            record_exception_in_span(refused)
            if data.depends_on_check_id is None:
                raise
            logger.warning(
                "A group's new heartbeat depends on no check: %s", refused.message
            )
            return await HeartbeatGroupCoreService._create(
                db, data.model_copy(update={"depends_on_check_id": None})
            )
        return check
