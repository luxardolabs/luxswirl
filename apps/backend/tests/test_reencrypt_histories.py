"""Databases several field-encryption keys wrote, repaired as the guide says to.

Each test is one history an operator can bring: a heartbeat made under the other
key, a key lost for good, the only copy of a key in the env file, a value stored
quoted or within another. None of it may end in a value lost that a key still reads.
"""

from __future__ import annotations

import asyncio
import io
import json
import re
import time
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from _paths import REPO_ROOT
from app.core.config import settings
from app.core.datetime_utils import utc_now
from app.core.encrypted_types import (
    EncryptedJSON,
    EncryptedString,
    holds_token,
    is_token,
)
from app.core.exceptions import (
    UnreadableEncryptedValuesException,
    ValidationException,
)
from app.crud.encrypted_value_crud import ENCRYPTED_TABLES
from app.models.base_model import Base
from app.models.enum_model import MaintenanceJobKind, MaintenanceJobStatus, UserRole
from app.models.maintenance_job_model import MaintenanceJob
from app.models.outside_watch_model import OutsideWatch
from app.scripts import reencrypt_fields
from app.services.core.admin_heartbeat_core_service import AdminHeartbeatCoreService
from app.services.core.field_encryption_core_service import FieldEncryptionCoreService
from app.services.core.heartbeat_core_service import HeartbeatCoreService
from cryptography.fernet import Fernet
from fixtures.factories import make_agent, make_check, make_check_result
from fixtures.heartbeats import job_call, make_heartbeat
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.integration
SVC = FieldEncryptionCoreService


def new_key() -> str:
    return Fernet.generate_key().decode()


def tok(key: str, plain: str) -> str:
    return Fernet(key.encode()).encrypt(plain.encode()).decode()


async def check(db: AsyncSession, **raw: str) -> UUID:
    agent = make_agent()
    db.add(agent)
    await db.flush()
    row = make_check(agent_id=agent.id, target="https://ours.test")
    db.add(row)
    await db.flush()
    for column, value in raw.items():
        await db.execute(
            text(f"UPDATE checks SET {column} = :v WHERE id = :i"),
            {"v": value, "i": row.id},
        )
    return row.id


async def raw(db: AsyncSession, column: str, check_id: UUID) -> str:
    return (
        await db.execute(
            text(f"SELECT {column} FROM checks WHERE id = :i"), {"i": check_id}
        )
    ).scalar_one()


async def keys_read(monkeypatch: pytest.MonkeyPatch, given: str) -> list[str]:
    """The keys the command takes from ``given`` on standard input. It starts a loop
    of its own, so it runs on a thread."""
    runs: list[list[str]] = []

    async def reencrypt(keys: list[str]) -> int:
        runs.append(keys)
        return 0

    with monkeypatch.context() as patched:
        patched.setattr(reencrypt_fields, "reencrypt", reencrypt)
        assert await asyncio.to_thread(reencrypt_fields.main, io.StringIO(given)) == 0
    (keys,) = runs
    return keys


def guide() -> str:
    text_ = (REPO_ROOT.parent.parent / "docs/guides/troubleshooting.md").read_text()
    return text_.split(
        "### Server refuses to start: encrypted values do not decrypt\n"
    )[1].split("\n### ")[0]


async def _heartbeat_then_right_key(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> tuple[UUID, str, str]:
    """A heartbeat and a check made in the week under the wrong key; then the
    right key is set."""
    wrong, right = new_key(), new_key()
    monkeypatch.setattr(settings.security, "field_encryption_key", wrong)
    beat, token = await make_heartbeat(db)
    await check(db)
    monkeypatch.setattr(settings.security, "field_encryption_key", right)
    await check(db)
    db.expunge_all()
    return beat, token, wrong


async def test_heartbeat_token_is_reencrypted(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    beat, token, wrong = await _heartbeat_then_right_key(db, monkeypatch)
    await SVC.reencrypt_from(db, [wrong])
    await SVC.require_readable(db)  # the server starts: delete other-keys.txt
    stored = (
        await db.execute(
            text("SELECT token FROM heartbeats WHERE check_id = :i"), {"i": beat}
        )
    ).scalar_one()
    configured = settings.security.field_encryption_key
    assert Fernet(configured.encode()).decrypt(stored.encode()).decode() == token


async def test_heartbeat_still_takes_calls_after_the_repair(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token, wrong = await _heartbeat_then_right_key(db, monkeypatch)
    await SVC.reencrypt_from(db, [wrong])
    await SVC.require_readable(db)
    assert await HeartbeatCoreService.record_call(db, token, job_call(failed=False))


async def test_heartbeat_list_loads_after_the_repair(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    beat, _, wrong = await _heartbeat_then_right_key(db, monkeypatch)
    await SVC.reencrypt_from(db, [wrong])
    await AdminHeartbeatCoreService.get_heartbeat(db, UserRole.EDITOR, beat)


async def test_startup_names_an_unreadable_heartbeat_token(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    beat, _, _ = await _heartbeat_then_right_key(db, monkeypatch)
    with pytest.raises(UnreadableEncryptedValuesException) as refused:
        await SVC.require_readable(db)
    assert "heartbeats.token" in refused.value.message


async def test_a_missed_heartbeat_is_still_recorded_after_the_repair(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    beat, _, wrong = await _heartbeat_then_right_key(db, monkeypatch)
    await SVC.reencrypt_from(db, [wrong])
    late = utc_now() + timedelta(days=30)
    assert await HeartbeatCoreService.record_missed(db, beat, late)


async def test_a_missed_heartbeat_under_one_key_is_recorded(
    db: AsyncSession, field_key: str
) -> None:
    beat, _ = await make_heartbeat(db)
    db.expunge_all()
    late = utc_now() + timedelta(days=30)
    assert await HeartbeatCoreService.record_missed(db, beat, late)


async def test_heartbeat_under_one_key_takes_calls(
    db: AsyncSession, field_key: str
) -> None:
    beat, token = await make_heartbeat(db)
    db.expunge_all()
    assert await HeartbeatCoreService.record_call(db, token, job_call(failed=False))
    await AdminHeartbeatCoreService.get_heartbeat(db, UserRole.EDITOR, beat)


@pytest.mark.parametrize("shape", ["quoted", "wrapped"])
async def test_odd_token_no_key_given_reads_is_refused(
    db: AsyncSession, field_key: str, shape: str
) -> None:
    second, third = new_key(), new_key()
    token = tok(third, '{"password": "p"}')
    odd = json.dumps(token) if shape == "quoted" else token[:76] + "\n" + token[76:]
    odd_id = await check(db, check_config=odd)
    await check(db, target=tok(second, "https://second.test"))
    with pytest.raises(UnreadableEncryptedValuesException):
        await SVC.reencrypt_from(db, [second])  # the third forgotten

    await SVC.reencrypt_from(db, [second, third])
    stored = await raw(db, "check_config", odd_id)
    once = Fernet(field_key.encode()).decrypt(stored.encode()).decode()
    assert once == '{"password": "p"}'


async def test_plain_token_no_key_given_reads_is_refused(
    db: AsyncSession, field_key: str
) -> None:
    second, third = new_key(), new_key()
    await check(db, check_config=tok(third, "{}"))
    await check(db, target=tok(second, "https://second.test"))
    with pytest.raises(UnreadableEncryptedValuesException):
        await SVC.reencrypt_from(db, [second])


@pytest.mark.parametrize("sep", [" ", ",", ", "])
async def test_keys_separated_by_other_than_a_newline_are_refused(
    db: AsyncSession, field_key: str, monkeypatch: pytest.MonkeyPatch, sep: str
) -> None:
    second, third = new_key(), new_key()
    await check(db, target=tok(third, "https://third.test"))
    keys = await keys_read(monkeypatch, second + sep + third)
    with pytest.raises(ValidationException):
        await SVC.reencrypt_from(db, keys)


async def test_quoted_repeats_and_right_key_are_not_counted(
    db: AsyncSession, field_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """.env allows quotes round a value; the guide says neither is counted."""
    other = new_key()
    await check(db, target=tok(other, "https://t"))
    given = f'"{field_key}"\n{other}\n"{other}"\n'
    report = await SVC.reencrypt_from(db, await keys_read(monkeypatch, given))
    assert report.other_keys == 1


async def test_one_key_a_line_crlf_no_final_newline(
    db: AsyncSession, field_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    second, third = new_key(), new_key()
    await check(db, target=tok(third, "https://third.test"))
    keys = await keys_read(monkeypatch, f"\ufeff{second}\r\n{third}")
    assert (await SVC.reencrypt_from(db, keys)).other_keys == 2


async def test_name_equals_value_line_is_refused_unprinted(
    db: AsyncSession, field_key: str
) -> None:
    key = new_key()
    for line in (
        f"SECURITY__FIELD_ENCRYPTION_KEY={key}",
        f"SECURITY__FIELD_ENCRYPTION_KEY='{key}'",
        f"KEY={key}",
        f"OLD={key}",
        f"export SECURITY__FIELD_ENCRYPTION_KEY={key}",
        f"backups/luxswirl-1/env:SECURITY__FIELD_ENCRYPTION_KEY={key}",
    ):
        with pytest.raises(ValidationException) as refused:
            await SVC.reencrypt_from(db, [line])
        assert key not in refused.value.message


async def test_the_list_of_removable_rows_can_be_had_with_no_other_key(
    db: AsyncSession, field_key: str
) -> None:
    """The other key is lost and there is no third: rows may be removed only by
    the command's list, so the command must give it."""
    lost = new_key()
    row = await check(db, target=tok(lost, "https://lost.test"))
    for given in ([], [field_key]):
        with pytest.raises(UnreadableEncryptedValuesException) as refused:
            await SVC.reencrypt_from(db, given)
        assert f"checks.target id={row}" in refused.value.message
        assert "nor the 0 other key(s) read them" in refused.value.message


def test_the_command_judges_without_input_when_every_other_key_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs: list[list[str]] = []

    async def reencrypt(keys: list[str]) -> int:
        runs.append(keys)
        return 1

    monkeypatch.setattr(reencrypt_fields, "reencrypt", reencrypt)

    assert reencrypt_fields.main(io.StringIO(""), ["--no-other-key"]) == 1
    assert runs == [[]]


def test_the_guide_keeps_the_key_in_use_before_it_is_replaced() -> None:
    """In a week under a wrong key, the env file can hold that key's only copy."""
    steps = guide()

    assert steps.index("copy the key the env file holds now") < steps.index("Set ")


def test_every_encrypted_column_is_judged_and_repaired() -> None:
    encrypted = {
        (table.name, column.name)
        for table in Base.metadata.tables.values()
        for column in table.columns
        if isinstance(column.type, EncryptedString | EncryptedJSON)
    }

    assert encrypted == {
        (table, column)
        for table, columns in ENCRYPTED_TABLES.items()
        for column in columns
    }


async def test_a_database_older_than_heartbeats_is_judged_and_repaired(
    db: AsyncSession, field_key: str
) -> None:
    other = new_key()
    row = await check(db, target=tok(other, "https://t"))
    await db.execute(
        text("DROP TABLE heartbeat_group_members, heartbeat_groups, heartbeats")
    )

    with pytest.raises(UnreadableEncryptedValuesException):
        await SVC.require_readable_before_migrating(db)
    report = await SVC.reencrypt_from(db, [other])

    assert report.reencrypted == [f"checks.target id={row}"]


async def test_a_copy_made_under_the_other_key_is_not_left_a_token(
    db: AsyncSession, field_key: str
) -> None:
    """1.0.21 read a token it could not decrypt as the value, so a clone made
    then holds a token within a token. Configured outside, other inside: the
    run counts it as read, and the guide deletes the inner key."""
    other = new_key()
    clone = await check(db, target=tok(field_key, tok(other, "https://real.test")))
    await check(db, target=tok(other, "https://x.test"))
    report = await SVC.reencrypt_from(db, [other])
    stored = await raw(db, "target", clone)
    value = Fernet(field_key.encode()).decrypt(stored.encode()).decode()
    assert value == "https://real.test"
    assert f"checks.target id={clone}" in report.reencrypted


async def test_the_guides_removal_sql_runs(db: AsyncSession, field_key: str) -> None:
    row = await check(db)
    agent_id = await db.scalar(
        text("SELECT agent_id FROM checks WHERE id = :i"), {"i": row}
    )
    db.add(make_check_result(check_id=row, agent_id=agent_id))
    job = MaintenanceJob(
        id=uuid4(),
        kind=MaintenanceJobKind.BULK_CHECK_DELETE,
        target_id=uuid4(),
        params={},
        status=MaintenanceJobStatus.QUEUED,
    )
    watch = OutsideWatch(url="https://hc.example.test/x", interval_minutes=5)
    db.add_all([job, watch])
    await db.flush()
    statements = re.findall(r'psql -U luxswirl -c "(.*)"', guide())
    rows = (row, job.id, watch.id)
    for statement, row_id in zip(statements, rows, strict=True):
        result = await db.execute(text(statement.replace("<id>", str(row_id))))
        assert result.rowcount == 1
    left = await db.scalar(
        text("SELECT count(*) FROM check_results WHERE check_id = :i"), {"i": row}
    )
    assert left == 0


PROSE = (
    "gMail login and inbox flow for the support team including the archive "
    "and search pages test"
)


def test_no_other_key_is_refused_while_keys_are_piped_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Added to the guide's own command, the key file is still there: judged without
    it, the values it reads would be listed as read by none."""
    runs: list[list[str]] = []

    async def reencrypt(keys: list[str]) -> int:
        runs.append(keys)
        return 0

    monkeypatch.setattr(reencrypt_fields, "reencrypt", reencrypt)
    key = new_key()

    assert reencrypt_fields.main(io.StringIO(f"\n{key}\n"), ["--no-other-key"]) == 1

    assert runs == []
    err = capsys.readouterr().err
    assert "--no-other-key" in err
    assert key not in err


@pytest.mark.parametrize("form", ["{}", "--other-key={}", "--no-other-key={}"])
def test_a_key_given_as_an_argument_is_refused_unprinted(
    capsys: pytest.CaptureFixture[str], form: str
) -> None:
    key = new_key()

    assert reencrypt_fields.main(io.StringIO(""), [form.format(key)]) == 1

    out = capsys.readouterr()
    assert "standard input" in out.err
    assert key not in out.out + out.err


async def test_prose_target_under_the_configured_key_does_not_refuse_the_repair(
    db: AsyncSession, field_key: str
) -> None:
    await check(db, target=tok(field_key, PROSE))
    await SVC.require_readable(db)
    other = new_key()
    await check(db, target=tok(other, "https://t.test"))
    report = await SVC.reencrypt_from(db, [other])
    assert len(report.reencrypted) == 1


async def test_prose_plaintext_target_does_not_refuse_the_start(
    db: AsyncSession, field_key: str
) -> None:
    assert not is_token(PROSE)
    await check(db, target=PROSE)
    await SVC.require_readable(db)


def test_the_guide_reads_this_installs_own_container() -> None:
    """A second install (`./setup.sh --name staging`) has a suffix to its containers'
    names, and the first one's key read in place of its own would look like the one."""
    line = re.search(r"`(docker inspect -f [^`]*)`", guide())

    assert line
    assert " $(docker compose ps -aq luxswirl_server) |" in line[1]


def _shapes(token: str) -> dict[str, str]:
    """A token as it can sit in a column that its key still decrypts."""
    return {
        "listed": f'["{token}"]',
        "escaped": f'\\"{token}\\"',
        "bracketed": f"({token}),",
        "continued": f"{token[:76]}\\\n{token[76:]}",
        "mailed": f"> {token[:76]}\n> {token[76:]}",
        "zero-width": f"{token[:40]}\u200b{token[40:]}",
        "other-alphabet": token.replace("-", "+").replace("_", "/"),
    }


@pytest.mark.parametrize("shape", list(_shapes("")))
async def test_whatever_its_key_still_decrypts_is_named_without_that_key(
    db: AsyncSession, field_key: str, shape: str
) -> None:
    lost = new_key()
    token = tok(lost, "https://x.test/a/b")
    while not ("-" in token[8:] and "_" in token[8:]):
        token = tok(lost, "https://x.test/a/b")
    stored = _shapes(token)[shape]
    assert Fernet(lost.encode()).decrypt(stored.encode()) == b"https://x.test/a/b"
    row = await check(db, target=stored)

    with pytest.raises(UnreadableEncryptedValuesException):
        await SVC.reencrypt_from(db, [])

    assert await raw(db, "target", row) == stored


def test_a_long_value_is_judged_at_once() -> None:
    started = time.monotonic()

    assert not holds_token("a" + "#" * 100_000 + "a")

    assert time.monotonic() - started < 1


def test_the_guides_command_for_a_lost_key_waits_for_no_input() -> None:
    """`-T` leaves standard input a pipe that stays open: without a file it hangs."""
    commands = re.findall(r"`([^`]*--no-other-key[^`]*)`", guide())

    assert commands
    assert all(command.endswith("< /dev/null") for command in commands)


async def test_empty_and_odd_values_keep_what_they_read(
    db: AsyncSession, field_key: str
) -> None:
    other = new_key()
    row = await check(
        db,
        target=tok(other, tok(field_key, tok(other, "https://deep.test"))),
        connection_string_encrypted="",
        check_config=json.dumps({"token": tok(other, "inner")}),
    )
    before = await raw(db, "check_config", row)
    await SVC.reencrypt_from(db, [other])
    f = Fernet(field_key.encode())
    assert f.decrypt((await raw(db, "target", row)).encode()) == b"https://deep.test"
    stored = await raw(db, "connection_string_encrypted", row)
    assert f.decrypt(stored.encode()) == b""
    assert f.decrypt((await raw(db, "check_config", row)).encode()).decode() == before
    again = await SVC.reencrypt_from(db, [other])
    assert not again.reencrypted
    assert not again.encrypted


async def test_the_guides_removal_removes_a_heartbeat(
    db: AsyncSession, field_key: str
) -> None:
    beat, _ = await make_heartbeat(db)
    agent_id = await db.scalar(
        text("SELECT agent_id FROM checks WHERE id = :i"), {"i": beat}
    )
    db.add(make_check_result(check_id=beat, agent_id=agent_id))
    await db.flush()
    statement = re.findall(r'psql -U luxswirl -c "(.*)"', guide())[0]
    result = await db.execute(text(statement.replace("<id>", str(beat))))
    assert result.rowcount == 1
    assert await db.scalar(text("SELECT count(*) FROM heartbeats")) == 0
