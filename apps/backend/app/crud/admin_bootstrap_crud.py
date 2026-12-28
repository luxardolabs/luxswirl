# luxarch:admin-bootstrap-crud asset v16 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit admin-bootstrap-crud`.
"""The user-table half of the admin bootstrap. `luxarch --emit admin-bootstrap-crud`.

Drop this in at `app/crud/admin_bootstrap_crud.py`. It is the ONLY module of the bootstrap that
knows your user model: the core service (`luxarch --emit admin-bootstrap`) calls these functions
and never touches a column. The standard is `luxarch --doc FLEET-ADMIN-BOOTSTRAP-STANDARD`.

What you edit is in the `EDIT THIS` regions: the model import, and the small functions that read
or write its columns. Everything else is the standard and is compared line for line, so
`luxarch --emit admin-bootstrap-crud --update app/crud/admin_bootstrap_crud.py` can carry your
regions onto a newer version. The model-import region also imports the clock the default
`_end_sessions` body reads: an app that ends sessions another way deletes that import with the body.

`count_users` is deliberately NOT editable. "There are no users" is the fact the whole standard
turns on: the seed applies only then, `/setup` exists only then. A count with a filter on it (no
ADMIN users, no user with THIS id) is a different fact. With it, an install whose admins were all
removed would re-create one from an environment password that is still set. It counts soft-deleted
rows too: counted through the soft-delete asset's session filter, an install whose users were all
soft-deleted would read as a first boot, re-seed and reopen `/setup`.

Every password set (a recovery reset, a change) ends the user's other sessions through
`_end_sessions` (FLEET-AUTH-SESSION-STANDARD §2.5): an owner resets because someone else got in, and
that someone must not stay signed in. On SQLite, `lock_first_boot` takes the database's write lock,
so two concurrent `/setup` submissions never both see zero users.

`_end_sessions` runs after the set has read the user under its row lock
(`get_by_login_for_update`), which the app's sign-in reads through too, so whatever it does there
sees every sign-in that committed first. Its cut-off must be read THERE: the database's `now()` is
the transaction's START, before the lock (and before the new hash was computed), so a sign-in that
commits in between carries a later stamp and survives the change: never `func.now()`, for
database-stamped sessions either. An app with a session table ends the
user's rows under the lock instead (revoke or delete them). The lock protects the change only if
the sign-in takes it too, so the app's login calls `AdminBootstrapCoreService.sign_in`, which
checks the password on the locked row; the unlocked read is `get_by_login_unlocked_not_for_sign_in`,
named for what it must not back.

An app holding credentials beside the session that act as the user (API tokens, app passwords)
ends them in `_end_other_credentials`, which every password set runs after the sessions and device
cookies end, in the same transaction under the user's row lock (§2.5: whoever got in before a
recovery reset holds none of them after it).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import re
import traceback
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, delete, event, false, func, select
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

# isort: split
# --- EDIT THIS: your user model. The fleet home is app/models/user_model.py, class User.
from sqlalchemy import update
from sqlalchemy.orm.attributes import flag_modified

from app.core.datetime_utils import utc_now
from app.models.api_token_model import ApiToken
from app.models.enum_model import UserRole
from app.models.session_model import Session
from app.models.user_model import User

if TYPE_CHECKING:
    # the set's own name for the time the core passes a password set: a type only, so an app that
    # ends sessions its own way, with no clock import, still type-checks
    from datetime import datetime as Stamp

# Any constant works. It names the PostgreSQL advisory lock that serialises first-boot creation, so
# two workers (or two replicas) starting on an empty database cannot both create a first admin.
_FIRST_BOOT_LOCK = 7_310_412_908_311_525_401

# The user row this module reads and writes, under a name the module binds itself: the core's
# signatures name it here (an imported `User` is not re-exported under strict typing).
UserRow = User


# --- EDIT THIS: a login as the lookup below compares it: the exact text by default. The sign-in
# throttle keys an unknown login on it, so a spelling the lookup treats as the same login shares its
# count. An app whose lookup ignores case returns `login.casefold()` here and compares the casefolded
# column below: edit the two together.
def login_key(login: str) -> str:
    return login


# --- EDIT THIS: the condition that finds a user by what they sign in with (the core's LOGIN_KIND:
# `User.username == login` for a username login).
def _login_matches(login: str) -> ColumnElement[bool]:
    matches: ColumnElement[bool] = User.username == login
    return matches


# --- EDIT THIS: build the first admin row. Set whatever marks an admin in YOUR model.
def _new_admin(login: str, password_hash: str, *, must_change_password: bool) -> User:
    return User(
        username=login,
        password_hash=password_hash,
        role=UserRole.ADMIN,
        full_name="Administrator",
        is_active=True,
        must_change_password=must_change_password,
        created_by="setup",
    )


# --- EDIT THIS: store a new password hash and the forced-change flag on an existing row.
def _store_password(
    user: User, password_hash: str, *, must_change_password: bool
) -> None:
    user.password_hash = password_hash
    user.must_change_password = must_change_password
    # A new password also lifts a failed-login lockout: the recovery reset exists for
    # the owner who is locked out.
    user.failed_login_attempts = 0
    user.locked_until = None
    user.password_changed_at = utc_now()
    # Both are written whatever the read said. `user` was read without a lock, and
    # a sign-in locking the account in between commits a lock that read never saw:
    # a flush of only the changed columns would leave `locked_until` standing. The
    # UPDATE waits on that sign-in's row lock (`_end_sessions`) and then clears it.
    flag_modified(user, "failed_login_attempts")
    flag_modified(user, "locked_until")


# --- EDIT THIS: end every session this user holds (FLEET-AUTH-SESSION-STANDARD §2.1 and §2.5). The
# fleet default is a `sessions_valid_after` the auth dependency compares with a token's issued-at; a
# session table deletes the user's rows here instead. It runs in the same transaction as the new hash.
# The cut-off uses the clock that stamps what it is compared with: the app's, which stamps a token's
# issued-at; an app whose session rows the database stamps uses that clock here (`func.now()`).
async def _end_sessions(db: AsyncSession, user: User) -> None:
    # Lock the user row before the purge (autoflush is off, so the new hash is
    # not yet written): a sign-in that already checked the old password holds
    # the row, so the purge waits for its session to commit and ends it; one
    # that comes later waits for this reset and checks the new hash.
    await db.execute(select(User.id).where(User.id == user.id).with_for_update())
    await db.execute(delete(Session).where(Session.user_id == user.id))


# --- EDIT THIS: revoke every device cookie of this user (the sign-in throttle's device-cookie
# protocol). Only a password set (a recovery reset, a change) runs it, in the same transaction as the
# new hash: a logout ends sessions and keeps the browser trusted, and a rehash revokes nothing. The
# fleet default stores `at` (an aware timestamp from the app's clock, which the core passes) in a
# `devices_valid_after` column of its own: never `sessions_valid_after`, which a logout moves too.
# The cut-off keeps its microseconds as PostgreSQL's timestamptz does; a column that truncates to the
# second would trust a cookie minted earlier in that second.
async def _revoke_devices(db: AsyncSession, user: User, at: Stamp) -> None:
    if "devices_valid_after" not in User.__mapper__.column_attrs:
        raise RuntimeError(
            "admin bootstrap: the user model has no mapped `devices_valid_after` column, so a "
            "password set would revoke no device cookie. Map the column (a nullable aware "
            "timestamp), or revoke them your app's way in the `_revoke_devices` EDIT THIS region "
            "of app/crud/admin_bootstrap_crud.py"
        )
    user.devices_valid_after = at


# --- EDIT THIS: end every other credential of this user that acts as them: an API token, an app
# password, a grant to another client (FLEET-AUTH-SESSION-STANDARD §2.5: a change to how the account
# signs in ends the account's other sessions). Every password set (a recovery reset, a change) runs it
# after `_end_sessions` and `_revoke_devices`, in the same transaction as the new hash, under the
# user's row lock; a logout and a rehash do not. Revoke or delete the rows here:
# `await db.execute(update(ApiToken).where(ApiToken.user_id == user.id,
# ApiToken.revoked_at.is_(None)).values(revoked_at=func.clock_timestamp()))`. A raise here rolls the
# password set back. The default is an app with no such credential.
# The path that CREATES such a credential takes the same lock: this row's lock does not hold back an
# insert, so a token made by a request the gate let in before the set would outlive it. Before it makes
# one, and in the same transaction, it awaits the session gate's `signed_in_locked(request, db)`, which
# locks this row and refuses a session the set has ended; an app with a session layer of its own reads
# the user through `get_by_login_for_update`, then checks its session again on that read. That lock comes first: a route an API token signs in
# locks this row before it writes any credential's (a last-used stamp too), as a set does, or the two
# wait on each other and PostgreSQL fails one. The set itself
# runs at READ COMMITTED (`_require_read_committed`), or a credential committed while it waited for the row
# would be invisible to the revoke here.
async def _end_other_credentials(db: AsyncSession, user: User) -> None:
    await db.execute(
        update(ApiToken)
        .where(ApiToken.user_id == user.id, ApiToken.revoked_at.is_(None))
        .values(revoked_at=utc_now())
    )


# --- EDIT THIS: the moment before which no device cookie of this user counts: the cut-off
# `_revoke_devices` sets. An aware timestamp (a naive one is read as UTC); None revokes nothing.
def devices_valid_after(user: User) -> object:
    return getattr(user, "devices_valid_after", None)


# --- EDIT THIS: whether this account may sign in at all: the standard's `is_active` column, which
# the user model must map (FLEET-ADMIN-BOOTSTRAP-STANDARD). A model without it refuses every
# sign-in loudly, never silently lets a disabled account in.
def may_sign_in(user: User) -> bool:
    if "is_active" not in User.__mapper__.column_attrs:
        raise RuntimeError(
            "admin bootstrap: the user model maps no `is_active` column, so a disabled account "
            "cannot be told apart. Map it (FLEET-ADMIN-BOOTSTRAP-STANDARD), or decide it your "
            "app's way in the `may_sign_in` EDIT THIS region of app/crud/admin_bootstrap_crud.py"
        )
    active: bool = user.is_active
    return active


# --- EDIT THIS: the account's stable identity (its primary key): the sign-in throttle's key.
def identity_of(user: User) -> object:
    ident: object = user.id
    return ident


# --- EDIT THIS: the stored hash, for checking the current password on a change.
def password_hash_of(user: User) -> str:
    stored: str = user.password_hash
    return stored


# --- EDIT THIS: whether this user must change their password before doing anything else.
def password_change_required(user: User) -> bool:
    required: bool = user.must_change_password
    return required


def cut_off_seconds(valid_after: object) -> float | None:
    """`devices_valid_after`'s answer as epoch seconds (a naive one is read as UTC), else None."""
    if not isinstance(valid_after, dt.datetime):
        return None
    after = (
        valid_after.replace(tzinfo=dt.UTC)
        if valid_after.tzinfo is None
        else valid_after
    )
    return after.timestamp()


def encodable(text: str) -> bool:
    """Whether UTF-8 can carry `text`: a lone surrogate is the one `str` it cannot. No column, hasher
    or stored token holds such text, so it is the wrong value of whatever field it was sent as."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def bindable(db: AsyncSession, login: str) -> bool:
    """Whether `login` can be looked up; any other is nobody's. UTF-8 can encode it, on PostgreSQL it
    holds no NUL (its driver binds neither), and `login_key` reads it."""
    if not encodable(login):
        return False
    try:
        login_key(login)
    except ValueError:
        return False
    return "\x00" not in login or db.get_bind().dialect.name != "postgresql"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def schedule_key(user: User, login: str) -> str:
    """The sign-in throttle's key for a guess at `user` through `login`. It holds the login too, or an
    account's two logins would share the wait that two unknown ones do not; and the hash's digest, not its
    text: hashes of one scheme share a long prefix."""
    stored = password_hash_of(user)
    hashed = _digest(stored) if isinstance(stored, str) and stored else "none"
    return f"user:{identity_of(user)}:{_digest(login_key(login))}:{hashed}"


async def lock_first_boot(db: AsyncSession) -> None:
    """Hold the first-boot lock until this transaction ends.

    The count-then-insert that follows is only a re-check if nobody else can insert in between.
    Under READ COMMITTED two transactions both see zero users and both insert; the lock makes the
    second one wait, then see the first one's admin, then stop. PostgreSQL: an advisory lock.
    SQLite: a write that matches no row, which takes the database's write lock for the rest of the
    transaction (a second writer waits, up to its busy timeout)."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(_FIRST_BOOT_LOCK)))
    elif dialect == "sqlite":
        await db.execute(delete(User).where(false()))


async def count_users(db: AsyncSession) -> int:
    """Every row of the user table, unfiltered: a soft-deleted one too (`include_deleted`, the soft-delete
    asset's opt-out of its session filter, which no other session reads). Zero means a first boot."""
    statement = (
        select(func.count()).select_from(User).execution_options(include_deleted=True)
    )
    return (await db.scalar(statement)) or 0


async def get_by_login_unlocked_not_for_sign_in(
    db: AsyncSession, login: str
) -> User | None:
    """The user, read WITHOUT the row lock: the core's own reads that check no password (whether
    a change is forced, the lockout's count before a change locks the row). Never check a password
    on what it returns: a sign-in verified on an unlocked read issues its session after a reset
    that landed meanwhile ended the user's sessions. Sign in through
    `AdminBootstrapCoreService.sign_in`."""
    return (await db.scalars(select(User).where(_login_matches(login)))).first()


async def read_and_let_go(db: AsyncSession, login: str) -> User | None:
    """The user `login` names, for a question asked before the sign-in, which must be the request's first
    database work: the row leaves the session and a transaction this read began ends, whatever it met.
    Never check a password on it."""
    if not bindable(db, login):
        return None
    began = not db.in_transaction()
    try:
        user = await get_by_login_unlocked_not_for_sign_in(db, login)
        if began and user is not None:
            db.expunge(user)
        return user
    finally:
        if began and db.in_transaction():
            await db.rollback()


async def get_by_login_for_update(db: AsyncSession, login: str) -> User | None:
    """The user, read fresh and locked until this transaction ends: the read every password set
    makes before it checks and writes the row.

    A set reads the row, checks it (the current password), then writes it. A recovery reset or a
    second change that commits in between would be overwritten, so this read takes the row's lock
    and the other set waits for this transaction. PostgreSQL: `FOR NO KEY UPDATE`
    (`key_share=True`), with `populate_existing` so a row already in the session (the auth
    dependency loaded it) is re-read, not trusted. It conflicts with itself, with `FOR UPDATE` and
    with the UPDATE a set issues, so two sets still take turns; it does not conflict with the
    `FOR KEY SHARE` an insert of a row whose foreign key references this user holds until its
    transaction ends (a magic-link token, a session row), which plain `FOR UPDATE` would wait on
    for as long as that transaction stays open. `FOR SHARE` (`read=True`) would not do: two sets
    could both hold it, both check, and both write. SQLite has no row lock: the write that matches
    no row takes the database's write lock first, as `lock_first_boot` does, so the read sees every
    committed write and no other writer commits until this transaction ends. The app's sign-in reads through it too, before it verifies a
    password and writes the row or issues a session; anything that commits in a transaction of its
    own (a failed-attempt count) runs before this read, or it waits on this transaction."""
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(delete(User).where(false()))
    statement = (
        select(User)
        .where(_login_matches(login))
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return (await db.scalars(statement)).first()


class RefusedRowError(ValueError):
    """The app's users table, or its model, refused the first admin's row for what it holds. The message
    is safe to show: the error's `kind`, never the statement, whose parameters hold the hash. `where`,
    for the log, is the line that raised: a validator that refuses this login, or a mistake in
    `_new_admin` that refuses every one."""

    def __init__(self, kind: str, where: str) -> None:
        super().__init__(f"the app's users table refused this account ({kind})")
        self.kind = kind
        self.where = where


# What a table answers to a value it will not hold. PostgreSQL's SQLSTATEs (its manual, appendix A): too
# long, characters the database's encoding lacks, a CHECK or a domain's, an exclusion, a trigger's RAISE.
# SQLite's names for a CHECK and a trigger's RAISE. Never a NOT NULL or a foreign key: those are a column
# `_new_admin` leaves out, the same for every login, and stop startup.
_REFUSALS = frozenset(
    {"22001", "22021", "22P05", "23514", "23P01", "P0001"}
    | {"SQLITE_CONSTRAINT_CHECK", "SQLITE_CONSTRAINT_TRIGGER"}
)
_ROW_ERRORS = (StatementError, ValueError, AssertionError)


def _refusal(exc: StatementError | ValueError | AssertionError) -> str | None:
    """The kind of refusal `exc` is (`_REFUSALS`, or the error of the model's own validator), or None
    for an error that is no fault of the values: a database that is down, a column not migrated."""
    if not isinstance(exc, StatementError):
        return type(exc).__name__
    if isinstance(exc.orig, ValueError):
        return type(exc.orig).__name__
    codes = (
        getattr(exc.orig, name, None)
        for name in ("sqlstate", "pgcode", "sqlite_errorname")
    )
    return next((code for code in codes if code in _REFUSALS), None)


def _redacted(line: str, login: str, password_hash: str) -> str:
    """`line` without the login, in any case and as `login_key` stores it, or the hash."""
    try:
        stored = login_key(login)
    except Exception:
        stored = login  # an app's rule that cannot read this login: the typed forms are redacted
    for secret in sorted(
        {login, login.casefold(), stored, password_hash} - {""}, key=len, reverse=True
    ):
        line = re.sub(re.escape(secret), "[redacted]", line, flags=re.IGNORECASE)
    return line


async def add_admin(
    db: AsyncSession, login: str, password_hash: str, *, must_change_password: bool
) -> User:
    """The first admin's row, flushed. RefusedRowError when the table refuses what it holds: the insert runs in a
    savepoint, so the caller's transaction, and the first-boot lock it holds, go on."""
    try:
        async with db.begin_nested():
            user = _new_admin(
                login, password_hash, must_change_password=must_change_password
            )
            db.add(user)
            await db.flush()
    except _ROW_ERRORS as exc:
        kind = _refusal(exc)
        if kind is None:
            # the driver's own line alone: the statement's parameters, and PostgreSQL's DETAIL, are the row
            line = _redacted(
                str(getattr(exc, "orig", exc)).partition("\n")[0], login, password_hash
            )
            raise RuntimeError(
                f"the first admin's row was not written: {type(exc).__name__}: {line}"
            ) from None
        at = traceback.extract_tb(exc.__traceback__)[-1]
        raise RefusedRowError(kind, f"{at.filename}:{at.lineno}") from None
    return user


def raised_at(exc: BaseException) -> str:
    """`exc` by its type and the line that raised it, never its text, which can hold the row."""
    at = traceback.extract_tb(exc.__traceback__)[-1]
    return f"{type(exc).__name__} at {at.filename}:{at.lineno}"


@contextlib.asynccontextmanager
async def errors_caught(db: AsyncSession) -> AsyncIterator[list[str]]:
    """The database errors `db` meets inside the block outside a savepoint begun inside it, by type:
    one the block goes on past was caught, and what its statement was for is not done."""
    session, bound = db.sync_session, await db.connection()
    outer, seen = session.get_nested_transaction(), []

    def heard(context: ExceptionContext) -> None:
        here = context.connection is bound.sync_connection
        if here and session.get_nested_transaction() is outer:
            seen.append(f"{type(context.original_exception).__name__}, caught")

    event.listen(bound.engine.sync_engine, "handle_error", heard)
    try:
        yield seen
    finally:
        event.remove(bound.engine.sync_engine, "handle_error", heard)


async def rehash(db: AsyncSession, user: User, password_hash: str) -> None:
    """Replace a stored hash made at an older cost with `password_hash` of the same password, on a
    sign-in: the forced-change flag and every session are left as they are."""
    _store_password(
        user, password_hash, must_change_password=password_change_required(user)
    )
    await db.flush()


async def _require_read_committed(db: AsyncSession) -> None:
    """Refuse a password set on PostgreSQL at any isolation level but READ COMMITTED, its default.

    The set waits for the user's row, then `_end_other_credentials` revokes what it finds. Under
    REPEATABLE READ it finds what was there before the wait, so a token committed meanwhile outlives
    the set, and the set still answers success; SERIALIZABLE helps only if the other side runs it too."""
    if db.get_bind().dialect.name != "postgresql":
        return
    level = await db.scalar(select(func.current_setting("transaction_isolation")))
    if level != "read committed":
        raise RuntimeError(
            f"admin bootstrap: a password set ran at isolation level `{level}`, where a credential "
            "made while it waited outlives it. Run it at READ COMMITTED, PostgreSQL's default"
        )


async def set_password(
    db: AsyncSession,
    user: User,
    password_hash: str,
    *,
    must_change_password: bool,
    devices_revoked_at: Stamp,
) -> None:
    """Store a new hash: every session ends, every device cookie of the account is revoked as
    of `devices_revoked_at`, the core's clock, and every other credential of the user ends."""
    await _require_read_committed(db)
    _store_password(user, password_hash, must_change_password=must_change_password)
    await _end_sessions(db, user)
    await _revoke_devices(db, user, devices_revoked_at)
    await _end_other_credentials(db, user)
    await db.flush()
