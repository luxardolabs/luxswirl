"""The user, setting and registration key tools, over the wire.

Each does what its admin API route does, under the core's own rules: the last active
admin, one's own account, the password policy, what a setting governs.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from app.core import rate_limit
from app.core.display_settings import current_display_settings, update_display_settings
from app.core.exceptions import AuthorizationException
from app.mcp.context import set_db, set_principal
from app.mcp.tools import HANDLERS
from app.models.registration_key_model import RegistrationKey
from app.models.user_model import User
from app.schemas.api_token_schema import ApiPrincipal
from app.schemas.auth_schema import CurrentUserDTO
from app.services.core.auth_core_service import AuthCoreService
from app.services.core.password_core_service import PasswordCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_user
from fixtures.mcp_wire import McpCaller, mcp_http, token_for, user_with_token
from limits import RateLimitItemPerHour
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

GOOD = "Correct-Horse-9"


@pytest.fixture
async def admin(db: AsyncSession) -> tuple[User, str]:
    await SettingsCoreService.ensure_default_settings(db)
    user, token = await user_with_token(db, "admin", ["*"])
    db.expunge(user)  # keeps its id and name past the tests' `expire_all`
    return user, token


async def _user(db: AsyncSession, **overrides: object) -> UUID:
    user = make_user(**overrides)
    db.add(user)
    await db.flush()
    return user.id


async def _row(db: AsyncSession, user_id: UUID) -> User | None:
    db.expire_all()
    return await db.scalar(select(User).where(User.id == user_id))


# ── Users ───────────────────────────────────────────────────────────────────


async def test_users_are_listed_filtered_and_read(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    ada = await _user(db, role="viewer", username="ada", is_active=False)
    bob = await _user(db, role="viewer", username="bob")
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        viewers = await caller.ok("list_users", role="viewer")
        inactive = await caller.ok("list_users", is_active=False)
        active = await caller.ok("list_users", role="viewer", is_active=True)
        found = await caller.ok("list_users", search="ad", role="viewer")
        paged = await caller.ok("list_users", role="viewer", per_page=1, page=2)
        failed, one = await caller.call("get_user", user_id=str(ada))
        bad_role = await caller.refused("list_users", role="root")

    def ids(page: dict[str, list[dict[str, str]]]) -> set[str]:
        return {u["id"] for u in page["items"]}

    assert ids(viewers) == {str(ada), str(bob)}
    assert ids(inactive) == ids(found) == {str(ada)}
    assert ids(active) == {str(bob)}
    assert len(paged["items"]) == 1
    assert not failed and '"ada"' in one and "password_hash" not in one
    assert "viewer" in bad_role


async def test_a_user_is_created_changed_unlocked_and_deleted(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        made = await caller.ok(
            "create_user", username="ada", password=GOOD, role="editor"
        )
        user_id = UUID(made["id"])
        row = await _row(db, user_id)
        assert row is not None and row.must_change_password is True
        assert row.created_by == admin[0].username
        row.failed_login_attempts = 5
        await db.flush()

        changed = await caller.ok(
            "update_user", user_id=str(user_id), changes={"full_name": "Ada L"}
        )
        nothing = await caller.refused("update_user", user_id=str(user_id))
        await caller.ok("unlock_user", user_id=str(user_id))
        row = await _row(db, user_id)
        assert row is not None and row.failed_login_attempts == 0
        gone = await caller.ok("delete_user", user_id=str(user_id))
        again = await caller.refused("delete_user", user_id=str(user_id))

    assert changed["full_name"] == "Ada L" and changed["role"] == "editor"
    assert "changes is required" in nothing
    assert gone == {"id": str(user_id), "deleted": True}
    assert "not found" in again
    assert await _row(db, user_id) is None


@pytest.mark.parametrize(
    ("arguments", "says"),
    [
        ({"username": "ada", "password": "short"}, "at least"),
        ({"username": "taken", "password": GOOD}, "already exists"),
        ({"username": "ada", "password": GOOD, "email": "a@b.test"}, "email"),
    ],
)
async def test_a_user_the_rules_refuse_is_not_created(
    db: AsyncSession, admin: tuple[User, str], arguments: dict[str, str], says: str
) -> None:
    await _user(db, username="taken")
    async with mcp_http() as http:
        text = await McpCaller(http, admin[1]).refused("create_user", **arguments)

    assert says in text
    assert await db.scalar(select(User).where(User.username == "ada")) is None


async def test_the_last_active_admin_cannot_be_demoted_or_turned_off(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    me = str(admin[0].id)
    await _user(db, role="admin", is_active=False)
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        demoted = await caller.refused(
            "update_user", user_id=me, changes={"role": "viewer"}
        )
        off = await caller.refused(
            "update_user", user_id=me, changes={"is_active": False}
        )

    assert "last active admin" in demoted and "last active admin" in off
    row = await _row(db, UUID(me))
    assert row is not None and row.role == "admin" and row.is_active


async def test_no_one_deletes_their_own_account(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    await _user(db, role="admin")
    async with mcp_http() as http:
        text = await McpCaller(http, admin[1]).refused(
            "delete_user", user_id=str(admin[0].id)
        )

    assert "your own account" in text
    assert await _row(db, admin[0].id) is not None


async def test_a_password_reset_ends_the_user_s_sessions_and_tokens(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    user, theirs = await user_with_token(db, "editor", ["*"])
    _, session = await AuthCoreService().create_session(db, user.id)
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        weak = await caller.refused(
            "reset_user_password", user_id=str(user.id), new_password="short"
        )
        assert (await McpCaller(http, theirs).ok("whoami"))["role"] == "editor"
        reset = await caller.ok(
            "reset_user_password", user_id=str(user.id), new_password=GOOD
        )
        after = await McpCaller(http, theirs).send(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        )

    assert "at least" in weak
    assert reset["must_change_password"] is True
    assert after.status_code == 401
    assert await AuthCoreService().verify_session(db, session) is None
    row = await _row(db, user.id)
    assert row is not None
    assert PasswordCoreService.verify_password(GOOD, row.password_hash)


async def test_password_resets_are_limited_per_token(
    db: AsyncSession, admin: tuple[User, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rate_limit.mcp_password_resets, "limits", (RateLimitItemPerHour(1),)
    )
    first, second = await _user(db), await _user(db)
    before = await _row(db, second)
    assert before is not None
    old_hash = before.password_hash
    other = await token_for(db, admin[0].id, ["*"])
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        await caller.ok("reset_user_password", user_id=str(first), new_password=GOOD)
        over = await caller.refused(
            "reset_user_password", user_id=str(second), new_password=GOOD
        )
        row = await _row(db, second)
        assert row is not None and row.password_hash == old_hash
        await McpCaller(http, other).ok(
            "reset_user_password", user_id=str(second), new_password=GOOD
        )

    assert "Too many password resets" in over


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("create_user", {"username": "made-by-x", "password": GOOD}),
        ("update_user", {"changes": {"role": "admin"}}),
        ("delete_user", {}),
        ("reset_user_password", {"new_password": GOOD}),
        ("unlock_user", {}),
    ],
)
async def test_a_change_re_reads_that_the_caller_is_still_an_admin(
    db: AsyncSession, tool: str, arguments: dict[str, object]
) -> None:
    # Authenticated as an admin, demoted before the tool ran.
    await SettingsCoreService.ensure_default_settings(db)
    actor = await _user(db, role="editor")
    target = await _user(db, role="viewer")
    set_db(db)
    set_principal(
        ApiPrincipal(
            user=CurrentUserDTO.model_construct(
                id=actor, username="was-admin", role="admin", is_active=True
            ),
            token_id=uuid4(),
            token_name="t",
            token_expires_at=None,
            scopes=("*",),
        )
    )
    if tool != "create_user":
        arguments = {"user_id": str(target), **arguments}

    with pytest.raises(AuthorizationException):
        await HANDLERS[tool](arguments)

    row = await _row(db, target)
    assert row is not None and row.role == "viewer"


# ── Settings ────────────────────────────────────────────────────────────────


async def test_a_setting_is_listed_read_set_and_reset(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    name = "check.default_interval"
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        everything = await caller.ok("list_settings")
        database = await caller.ok("list_settings", category="database")
        before = await caller.ok("get_setting", setting=name)
        done = await caller.ok("set_setting", setting=name, value=120)
        stored = await SettingsCoreService.get_setting(db, name)
        back = await caller.ok("reset_setting", setting=name)

    assert name in {s["key"] for s in everything}
    assert {s["category"] for s in database} == {"database"}
    assert before["value"] == 60 and before["validation"] == {"min": 10, "max": 86400}
    assert done["value"] == stored == 120
    assert back["value"] == 60
    assert await SettingsCoreService.get_setting(db, name) == 60


@pytest.mark.parametrize(
    ("arguments", "says"),
    [
        ({"setting": "check.default_interval", "value": "120"}, "takes a int value"),
        ({"setting": "check.default_interval", "value": 5}, "minimum"),
        ({"setting": "check.default_interval"}, "value"),
        ({"setting": "metrics.bearer_token", "value": "mine"}, "is generated"),
        ({"setting": "no.such", "value": 1}, "not found"),
        ({"value": 1}, "setting is required"),
    ],
)
async def test_a_value_that_does_not_fit_leaves_the_setting(
    db: AsyncSession, admin: tuple[User, str], arguments: dict[str, object], says: str
) -> None:
    async with mcp_http() as http:
        text = await McpCaller(http, admin[1]).refused("set_setting", **arguments)

    assert says in text
    assert await SettingsCoreService.get_setting(db, "check.default_interval") == 60
    assert await SettingsCoreService.get_setting(db, "metrics.bearer_token") == ""


async def test_a_set_and_a_reset_apply_what_the_setting_governs(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    before = current_display_settings()
    try:
        async with mcp_http() as http:
            caller = McpCaller(http, admin[1])
            await caller.ok(
                "set_setting", setting="general.timezone", value="Asia/Tokyo"
            )
            applied = current_display_settings().timezone
            await caller.ok("reset_setting", setting="general.timezone")
            assert current_display_settings().timezone == "UTC"
    finally:
        update_display_settings(timezone=before.timezone)
    assert applied == "Asia/Tokyo"


async def test_a_new_metrics_token_replaces_the_old_one(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        first = (await caller.ok("create_metrics_token"))["token"]
        second = (await caller.ok("create_metrics_token"))["token"]

    assert first != second
    assert await SettingsCoreService.get_setting(db, "metrics.bearer_token") == second


# ── Registration keys ───────────────────────────────────────────────────────


async def test_a_registration_key_is_created_listed_and_revoked(
    db: AsyncSession, admin: tuple[User, str]
) -> None:
    async with mcp_http() as http:
        caller = McpCaller(http, admin[1])
        made = await caller.ok("create_registration_key", name="Lab", description="x")
        listed = await caller.ok("list_registration_keys")
        revoked = await caller.ok(
            "revoke_registration_key",
            registration_id=made["id"],
            reason="laptop lost",
        )
        again = await caller.refused(
            "revoke_registration_key", registration_id=made["id"]
        )
        active = await caller.ok("list_registration_keys")
        every = await caller.ok("list_registration_keys", include_revoked=True)
        unknown = await caller.refused(
            "get_registration_key", registration_id=str(uuid4())
        )
        the_key_itself = await caller.refused(
            "get_registration_key", registration_id=made["key"]
        )

    assert made["created_by"] == revoked["revoked_by"] == admin[0].username
    assert [k["id"] for k in listed["items"]] == [made["id"]]
    assert revoked["status"] == "revoked"
    assert revoked["revoked_reason"] == "laptop lost"
    assert "already" in again and "not found" in unknown
    assert "never the key itself" in the_key_itself
    assert active["items"] == [] and len(every["items"]) == 1
    db.expire_all()
    row = await db.get(RegistrationKey, UUID(made["id"]))
    assert row is not None and row.revoked_at is not None
