"""A MySQL check reads one option of its URL, `ssl`, and no save takes another.

`?SSL=true`, `?ssl-mode=REQUIRED` or `?sslmode=require` is how another client asks for
TLS. The check does not read them, and would connect in plain text without a word.
Every write refuses what it does not read, naming `ssl=true` and quoting nothing of the
URL, which holds the password. A check stored with one is still edited.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.core.exceptions import ValidationException
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.schemas.check_schema import CheckCreate, CheckUpdate
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_preview_core_service import CheckPreviewCoreService
from app.services.core.settings_core_service import SettingsCoreService
from fixtures.factories import make_agent, make_check
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration

SECRET = "s3cret-pw"
URL = f"mysql://monitor:{SECRET}@192.0.2.10:3306/db"
STORED = f"{URL}?ssl-mode=REQUIRED"

UNREAD = [
    "?SSL=true",
    "?ssl-mode=REQUIRED",
    "?sslmode=require",
    "?charset=utf8mb4",
    "?ssl=true&charset=utf8mb4",
    "?ssl",
    "?ssl=",
    "?ssl=false&ssl=true",
    "?ssl=maybe",
    "#ssl=true",
    "&ssl=true",
    ";ssl-mode=REQUIRED",
    "%3Fssl=true",
    ";SSL Mode=Required",
    "&useSSL",
]


async def _agent(db: AsyncSession) -> Agent:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    return agent


def _mysql(name: str = "mysql", **fields: Any) -> CheckCreate:
    fields.setdefault("target", "192.0.2.10")
    return CheckCreate(display_name=name, check_type="mysql", **fields)


async def _stored(db: AsyncSession, **fields: Any) -> Check:
    """A MySQL check saved with an option it ignored, before that was refused."""
    agent = await _agent(db)
    check = make_check(
        agent_id=agent.id,
        display_name="old-mysql",
        **{"check_type": "mysql", "target": STORED, **fields},
    )
    db.add(check)
    await db.flush()
    await db.refresh(check)
    return check


@pytest.mark.parametrize("field", ["target", "connection_string"])
@pytest.mark.parametrize("options", UNREAD)
async def test_a_new_check_with_an_option_it_does_not_read_is_refused(
    db: AsyncSession, options: str, field: str
) -> None:
    agent = await _agent(db)
    with pytest.raises(ValidationException, match="ssl=true") as refused:
        await CheckCoreService.create_check(
            db, agent.id, _mysql(**{field: URL + options})
        )
    assert SECRET not in str(refused.value)
    assert "monitor" not in str(refused.value)


@pytest.mark.parametrize(
    "options",
    ["", "?ssl=true", "?ssl=FALSE", "?ssl=required", "_ssl", "-a=b", "&a;b"],
)
async def test_what_the_check_reads_is_taken(db: AsyncSession, options: str) -> None:
    agent = await _agent(db)
    check = await CheckCoreService.create_check(
        db, agent.id, _mysql(connection_string=URL + options)
    )
    assert check.connection_string == URL + options


async def test_a_postgres_check_keeps_its_own_options(db: AsyncSession) -> None:
    agent = await _agent(db)
    url = f"postgresql://monitor:{SECRET}@192.0.2.10/db?sslmode=require"
    check = await CheckCoreService.create_check(
        db, agent.id, CheckCreate(display_name="pg", check_type="postgres", target=url)
    )
    assert check.target == url


@pytest.mark.parametrize("field", ["target", "connection_string"])
async def test_an_edit_to_one_is_refused(db: AsyncSession, field: str) -> None:
    check = await _stored(db, **{"target": URL, field: URL})
    with pytest.raises(ValidationException, match="ssl=true"):
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(**{field: STORED})
        )


async def test_a_check_made_a_mysql_one_is_held_to_it(db: AsyncSession) -> None:
    check = await _stored(db, check_type="postgres")
    with pytest.raises(ValidationException, match="ssl=true"):
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(check_type="mysql")
        )


async def test_a_target_the_check_goes_back_to_reading_is_held_to_it(
    db: AsyncSession,
) -> None:
    """A check with a connection string never reads its target, until it is cleared."""
    check = await _stored(db, connection_string=f"{URL}?ssl=true")
    with pytest.raises(ValidationException, match="ssl=true"):
        await CheckCoreService.update_check(
            db, check.id, CheckUpdate(connection_string=None)
        )


async def test_a_clone_of_a_stored_one_is_refused(db: AsyncSession) -> None:
    source = await _stored(db)
    with pytest.raises(ValidationException, match="ssl=true"):
        await CheckCoreService.clone_check(
            db, source.id, source.agent_id, CheckUpdate(display_name="copy")
        )


@pytest.mark.parametrize("field", ["target", "connection_string"])
async def test_a_stored_one_keeps_its_other_edits(db: AsyncSession, field: str) -> None:
    """The edit form sends the address back as it is stored."""
    check = await _stored(db, **{field: STORED})
    edited = await CheckCoreService.update_check(
        db,
        check.id,
        CheckUpdate(description="kept", interval_seconds=120, **{field: STORED}),
    )
    assert (edited.description, edited.interval_seconds) == ("kept", 120)
    assert getattr(edited, field) == STORED
    fixed = await CheckCoreService.update_check(
        db, check.id, CheckUpdate(**{field: f"{URL}?ssl=true"})
    )
    assert getattr(fixed, field) == f"{URL}?ssl=true"


async def test_a_stored_one_with_a_stray_space_keeps_its_other_edits(
    db: AsyncSession,
) -> None:
    """Every form sends an address back without the space around it."""
    check = await _stored(db, connection_string=f" {STORED} ")
    edited = await CheckCoreService.update_check(
        db, check.id, CheckUpdate(description="kept", connection_string=f"{STORED} ")
    )
    assert edited.description == "kept"


@pytest.mark.parametrize("space", ["", " "], ids=["control", "space"])
async def test_a_tcp_check_stored_with_no_port_keeps_its_other_edits(
    db: AsyncSession, space: str
) -> None:
    check = await _stored(db, check_type="tcp", target=f"{space}192.0.2.10{space}")
    edited = await CheckCoreService.update_check(
        db, check.id, CheckUpdate(description="kept", target="192.0.2.10")
    )
    assert edited.description == "kept"


@pytest.mark.parametrize(
    ("url", "status"), [(URL, "unknown"), (STORED, "error")], ids=["control", "unread"]
)
async def test_the_bulk_preview_says_what_the_save_refuses(
    db: AsyncSession, url: str, status: str
) -> None:
    protection = await SettingsCoreService.get_network_protection(db)
    async with AsyncClient() as http:
        row = await CheckPreviewCoreService._probe_target(
            "mysql", url, protection, http
        )
    assert row[0] == status
    assert ("ssl=true" in row[1]) is (status == "error")
    assert SECRET not in row[1]


async def test_a_connection_string_in_the_old_column_is_cleared(
    db: AsyncSession,
) -> None:
    """An earlier release kept it in a column of its own, still read."""
    check = await _stored(db, target=URL, connection_string_encrypted=f"{URL}?ssl=true")
    assert check.connection_string == f"{URL}?ssl=true"
    edited = await CheckCoreService.update_check(
        db, check.id, CheckUpdate(connection_string=None)
    )
    assert edited.connection_string is None


async def test_one_left_in_the_old_column_is_not_taken_up_by_a_change_of_type(
    db: AsyncSession,
) -> None:
    """The change judges the target it names; the agent would have read the column."""
    check = await _stored(
        db, check_type="ping", target="192.0.2.10", connection_string_encrypted=STORED
    )
    edited = await CheckCoreService.update_check(
        db, check.id, CheckUpdate(check_type="mysql", target=URL)
    )
    assert edited.connection_string is None
    assert edited.target == URL
