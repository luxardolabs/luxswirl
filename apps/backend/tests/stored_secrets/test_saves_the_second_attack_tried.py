"""Saves, imports, dirty rows, two admins and a key change, of stored secrets."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.exceptions import CheckBusyException
from app.core.rate_limit import limiter
from app.models.agent_model import Agent
from app.models.check_model import Check
from app.models.stored_secret_model import StoredSecret, StoredSecretAgent
from app.schemas.check_schema import CheckUpdate
from app.schemas.stored_secret_schema import StoredSecretUpdate
from app.services.core.agent_assignment_core_service import AgentAssignmentCoreService
from app.services.core.agent_key_core_service import AgentKeyCoreService
from app.services.core.check_api_core_service import CheckApiCoreService
from app.services.core.check_core_service import CheckCoreService
from app.services.core.check_transfer_core_service import CheckTransferCoreService
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService
from app.services.core.stored_secret_core_service import StoredSecretCoreService
from app.shared.agent_protocol import AGENT_FEATURES
from checks.test_check_forms_save_what_they_show import _posted, _save, _signed_in
from cryptography.fernet import Fernet
from fixtures.envelope import api_body
from fixtures.factories import make_agent, make_check
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from stored_secrets.scene import (
    CHECKS,
    DATABASE,
    LOGIN,
    SECRETS,
    VALUE,
    caller,
    given,
    holder,
    make_login,
    make_secret,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _limits(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings.security, "auth_enabled", True)
    limiter.reset()
    yield
    limiter.reset()


async def _all_served(db: AsyncSession, agent: Agent) -> list[dict[str, Any]]:
    listed = await CheckApiCoreService.check_list_for_agent(
        db, agent.id, verified_key_hash=agent.api_key_hash, features=AGENT_FEATURES
    )
    return listed.model_dump(mode="json")["checks"]


# ── 1. A save naming another secret, not given to the agent ──────────────────


@pytest.mark.parametrize("how", ["control-create", "change-to-it"])
async def test_a_save_naming_a_secret_the_agent_is_not_given_is_refused(
    db: AsyncSession, how: str
) -> None:
    admin = await caller(db)
    agent, other = await holder(db, "a"), await holder(db, "b")
    await make_secret(admin, agent)
    await make_secret(admin, other, name="theirs")
    login = LOGIN.replace(":db}}", ":theirs}}")
    if how == "control-create":
        answer = await make_login(admin, agent, connection_string=login)
    else:
        check = api_body(await make_login(admin, agent))
        answer = await admin.patch(
            f"{CHECKS}/{check['id']}", json={"connection_string": login}
        )
    assert answer.status_code == 422, answer.text


async def test_a_plain_login_changed_to_a_secret_is_judged_by_agent(
    db: AsyncSession,
) -> None:
    admin = await caller(db)
    agent, other = await holder(db, "a"), await holder(db, "b")
    await make_secret(admin, other, name="theirs")
    check = api_body(
        await make_login(
            admin, agent, connection_string="postgresql://u:plainpass@db.example.test/a"
        )
    )
    answer = await admin.patch(
        f"{CHECKS}/{check['id']}",
        json={"connection_string": LOGIN.replace(":db}}", ":theirs}}")},
    )
    assert answer.status_code == 422, answer.text


# ── 2. Dirty rows ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("origins", [[DATABASE], [DATABASE, "junk"], []])
async def test_an_address_that_is_none_costs_the_agents_other_checks_nothing(
    db: AsyncSession, origins: list[str]
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    api_body(await make_login(admin, agent))
    db.add(
        make_check(
            agent_id=agent.id,
            display_name="ping",
            check_type="ping",
            target="198.51.100.1",
        )
    )
    row = await db.get(StoredSecret, UUID(secret["id"]))
    assert row is not None
    row.origins = origins
    await db.flush()
    names = {c["check_type"] for c in await _all_served(db, agent)}
    assert names == {"ping", "postgres"}


@pytest.mark.parametrize(
    "config",
    [
        {"connection_string": LOGIN},
        None,
        {},
        {"connection_string": None},
        {"connection_string": 5},
        {"connection_string": [LOGIN]},
        {"connection_string": "{{secret:}}"},
        {"connection_string": "x", "query": ["{{secret:db}}"]},
    ],
    ids=str,
)
async def test_an_odd_config_is_served_or_left_out_never_an_error(
    db: AsyncSession, config: Any
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    db.add_all(
        [
            make_check(
                agent_id=agent.id,
                display_name="odd",
                check_type="postgres",
                target=DATABASE,
                check_config=config,
            ),
            make_check(
                agent_id=agent.id,
                display_name="ping",
                check_type="ping",
                target="198.51.100.1",
            ),
        ]
    )
    await db.flush()
    served = await _all_served(db, agent)
    assert "ping" in {c["check_type"] for c in served}
    assert VALUE not in str(served)


# ── 3. Import and clone ───────────────────────────────────────────────────────


@pytest.mark.parametrize("as_admin", [True, False])
async def test_an_overwrite_without_checks_admin_changes_no_closed_use(
    db: AsyncSession, as_admin: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent, query="SELECT 1"))
    entry = {
        "name": made["display_name"],
        "check_type": "postgres",
        "target": DATABASE,
        "connection_string": LOGIN,
        "query": "SELECT 2",
    }
    done = await CheckTransferCoreService.bulk_import_checks(
        db, agent.id, [entry], True, actor_is_admin=as_admin
    )
    assert len(done["errors"]) == (0 if as_admin else 1), done
    await db.flush()
    db.expire_all()
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    assert check.query == ("SELECT 2" if as_admin else "SELECT 1")
    await db.refresh(agent)
    assert (await given(db, agent))["value"] == VALUE


async def test_clones_are_judged(db: AsyncSession) -> None:
    admin, editor = await caller(db), await caller(db, "editor")
    agent, other = await holder(db, "a"), await holder(db, "b")
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent))
    url = f"{CHECKS}/{made['id']}/clone"
    ok = await admin.post(url, json={"display_name": "c1"})
    assert ok.status_code == 201, ok.text
    no = await editor.post(url, json={"display_name": "c2"})
    assert no.status_code == 403, no.text
    away = await admin.post(url, json={"display_name": "c3", "agent_id": str(other.id)})
    assert away.status_code == 422, away.text


# ── 4. Editor renames on the web, the shapes round one did not try ────────────


@pytest.mark.parametrize("kind", ["postgres-no-query", "mysql", "mysql-no-query"])
async def test_an_editor_renames_on_the_web(db: AsyncSession, kind: str) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent, origins=[DATABASE, "mysql://db.example.test"])
    fields: dict[str, Any] = {}
    if "mysql" in kind:
        fields = {
            "check_type": "mysql",
            "target": "mysql://db.example.test",
            "connection_string": "mysql://monitor:{{secret:db}}@db.example.test/app",
        }
    if "no-query" not in kind:
        fields["query"] = "SELECT 1"
    made = api_body(await make_login(admin, agent, **fields))
    check = await db.get(Check, UUID(made["id"]))
    assert check is not None
    async with await _signed_in(db, "editor") as web:
        page = await web.get(f"/checks/{check.id}/edit-form")
        posted = _posted(page.text, None, display_name="renamed")
        assert await _save(web, check, "update", posted) == 200


@pytest.mark.parametrize("auth", [True, False])
async def test_a_rename_is_not_judged_by_the_secret(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch, auth: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent))
    monkeypatch.setattr(settings.security, "auth_enabled", auth)
    answer = await admin.patch(f"{CHECKS}/{made['id']}", json={"display_name": "n"})
    assert answer.status_code == 200, answer.text


# ── 5. A secret whose only agent was deleted, on the web ──────────────────────


@pytest.mark.parametrize("deleted", [False, True])
async def test_a_note_is_saved_on_a_secret_whose_agent_is_gone(
    db: AsyncSession, deleted: bool
) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent))
    if deleted:
        await db.execute(text("DELETE FROM stored_secret_agents"))
        db.expire_all()
    async with await _signed_in(db, "admin") as web:
        page = await web.get(f"/settings/secrets/{secret['id']}/edit")
        data: dict[str, list[str]] = {}
        for name, value in _posted(page.text, None, description="a note"):
            data.setdefault(name, []).append(value)
        answer = await web.post(f"/settings/secrets/{secret['id']}", data=data)
    assert answer.status_code == 200, answer.text


# ── 6. What the server does with a result whose error_type was masked ─────────


# ── 7. The key change ─────────────────────────────────────────────────────────


async def test_reencrypt_covers_the_longest_value(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    long = "\U0001f600" * 4096
    secret = api_body(await make_secret(admin, agent, secret_value=long))
    other = Fernet.generate_key()
    await db.execute(
        text("UPDATE stored_secrets SET value = :v WHERE id = :i"),
        {"v": Fernet(other).encrypt(long.encode()).decode(), "i": UUID(secret["id"])},
    )
    db.expire_all()
    report = await FieldEncryptionCoreService.reencrypt_from(db, [other.decode()])
    db.expire_all()
    assert any("stored_secrets.value" in r for r in report.reencrypted)
    row = await db.get(StoredSecret, UUID(secret["id"]))
    assert row is not None and row.value == long


# ── 8. A secret changed while an import holds it ──────────────────────────────


@pytest.mark.parametrize("held_for", [1, 8], ids=["control", "long-import"])
async def test_a_change_beside_a_long_import_is_answered_busy(
    worker_db: Any, held_for: int
) -> None:
    async with worker_db() as s:
        agent = make_agent(
            agent_name="edge",
            features=list(AGENT_FEATURES),
            recovery_secret_hash=uuid4().hex,
        )
        secret = StoredSecret(
            name="db", value=VALUE, value_set_at=utc_now(), origins=[DATABASE]
        )
        s.add_all([agent, secret])
        await s.flush()
        s.add(StoredSecretAgent(secret_id=secret.id, agent_id=agent.id))
        await s.commit()
        agent_id, secret_id = agent.id, secret.id
    ready = asyncio.Event()

    async def importing() -> None:
        async with worker_db() as s:
            await s.execute(text("SET LOCAL statement_timeout = 0"))
            done = await CheckTransferCoreService.bulk_import_checks(
                s,
                agent_id,
                [
                    {
                        "name": "login",
                        "check_type": "postgres",
                        "target": DATABASE,
                        "connection_string": LOGIN,
                    }
                ],
                False,
                actor_is_admin=True,
            )
            assert done["created"] == 1, done
            ready.set()
            await asyncio.sleep(held_for)  # the import's other entries
            await s.commit()

    task = asyncio.create_task(importing())
    await asyncio.wait_for(ready.wait(), 30)
    began = time.monotonic()
    failed: Exception | None = None
    async with worker_db() as s:
        try:
            await StoredSecretCoreService.update_secret(
                s, "root", secret_id, StoredSecretUpdate(description="note")
            )
            await s.commit()
        except Exception as e:
            failed = e
            await s.rollback()
    waited = time.monotonic() - began
    await task
    assert failed is None or isinstance(failed, CheckBusyException), (
        type(failed).__name__,
        str(failed)[:200],
        round(waited, 1),
    )


# ── 9. Moves ──────────────────────────────────────────────────────────────────


async def test_a_move_to_an_agent_without_the_secret_is_refused(
    db: AsyncSession,
) -> None:

    admin = await caller(db)
    agent, other = await holder(db, "a"), await holder(db, "b")
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent))
    done = await CheckCoreService.bulk_modify(
        db, [UUID(made["id"])], CheckUpdate(), other.id, actor_is_admin=True
    )
    assert done["success_count"] == 0, done
    assert (await db.scalar(select(Check.agent_id))) == agent.id


async def test_an_address_removed_then_the_check_renamed(db: AsyncSession) -> None:
    admin, agent = await caller(db), await holder(db)
    secret = api_body(await make_secret(admin, agent, origins=[DATABASE, "mysql://x"]))
    made = api_body(await make_login(admin, agent))
    r = await admin.patch(f"{SECRETS}/{secret['id']}", json={"origins": ["mysql://x"]})
    assert r.status_code == 200, r.text
    r = await admin.patch(f"{CHECKS}/{made['id']}", json={"display_name": "z"})
    assert r.status_code == 200, r.text
    assert (await given(db, agent))["value"] is None


# ── 10. Two admins at once ────────────────────────────────────────────────────


@pytest.mark.parametrize("meanwhile", [None, "agent", "editors"])
async def test_a_note_saved_from_an_open_form_gives_back_nothing_taken_away(
    db: AsyncSession, meanwhile: str | None
) -> None:
    """One admin has the form open; another takes an agent away, or closes the secret
    to editors. The first then saves only a note."""
    admin = await caller(db)
    a, b = await holder(db, "a"), await holder(db, "b")
    secret = api_body(await make_secret(admin, a, b, editors_may_use=True))
    one = f"{SECRETS}/{secret['id']}"
    async with await _signed_in(db, "admin") as web:
        page = await web.get(f"/settings/secrets/{secret['id']}/edit")
        taken: dict[str, Any] = {
            None: {},
            "agent": {"agent_ids": [str(a.id)]},
            "editors": {"editors_may_use": False},
        }[meanwhile]
        assert (await admin.patch(one, json=taken)).status_code == 200
        data: dict[str, list[str]] = {}
        for name, value in _posted(page.text, None, description="a note"):
            data.setdefault(name, []).append(value)
        await web.post(f"/settings/secrets/{secret['id']}", data=data)
    after = api_body(await admin.get(one))
    if meanwhile == "agent":
        assert after["agent_ids"] == [str(a.id)]
    elif meanwhile == "editors":
        assert after["editors_may_use"] is False
    else:
        assert after["description"] == "a note"


# ── 11. What a check read over the API says, sent back ────────────────────────


@pytest.mark.parametrize("field", ["description", "connection_string"])
async def test_a_check_read_and_sent_back_keeps_its_secret(
    db: AsyncSession, field: str
) -> None:
    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    made = api_body(await make_login(admin, agent))
    one = f"{CHECKS}/{made['id']}"
    read = api_body(await admin.get(one))
    assert read["connection_string"] == LOGIN, read["connection_string"]
    answer = await admin.patch(one, json={field: read[field]})
    assert answer.status_code == 200, answer.text
    assert (await given(db, agent))["value"] == VALUE


# ── 12. The heartbeat path: held out, admitted, a key shown then recovered ────


async def test_the_version_moves_with_what_the_agent_may_have(db: AsyncSession) -> None:

    admin, agent = await caller(db), await holder(db)
    await make_secret(admin, agent)
    await make_login(admin, agent)
    version = AgentAssignmentCoreService.config_version
    first = await version(db, agent)
    assert (await given(db, agent))["value"] == VALUE
    await AgentKeyCoreService.regenerate_agent_key(db, agent.id)
    shown = await version(db, agent)
    assert (await given(db, agent))["value"] is None
    agent.api_key_shown_at = None
    await db.flush()
    again = await version(db, agent)
    assert (await given(db, agent))["value"] == VALUE
    assert len({first, shown}) == 2 and again != shown
