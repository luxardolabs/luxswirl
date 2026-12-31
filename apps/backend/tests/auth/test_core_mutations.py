# luxarch:core-mutations asserter v1 — DO NOT edit the marker line above.
#
# WHY THIS FILE EXISTS
# A core method reached by a worker, a scheduler or a CLI has no route to gate it, so the method itself
# decides whether the user it acts for may act. Whether it does, and before it writes anything, is a fact
# about the running code: a check can drop its own answer, sit in a helper a subclass replaces, or run
# after the first write. So this asks the code. Each core mutation is called with the same arguments, on a
# real session: for a user who may not act, it must refuse and write nothing; for one who may, it must
# write.
#
# WHAT IT CHECKS, per entry of MUTATIONS, for each of its cases
#   1. The case runs the very method: the service is an instance of the class itself (or of an app class that
#      inherits the method). Nothing it holds, and nothing in the method's module, is a mock or test code: a
#      stand-in permission service proves what the stand-in does. Every session the service or an argument
#      holds is the one the case returns.
#   2. The acting user is the parameter `user_id`, or `actor_id` / `current_user_id` where the method has one
#      (its `user_id` is then whom it acts ON). One of another name (`granted_by`, `deleted_by`) is renamed
#      `actor_id`. Every user of the case is a row of USER_MODEL.
#   3. For each DENIED user the method raises, and by then nothing was written: no statement that writes has
#      reached any engine of the process, and the session holds nothing it would write (it is flushed to
#      see). An INSERT into one of AUDIT_TABLES is no such write: a refusal may record itself, and commit.
#   4. For the ALLOWED user, with the same arguments, it returns, and writes. So what stopped the denied user
#      was who they are, whatever the exception is called: "not found" from a query scoped to the owner is as
#      good a refusal as a "forbidden". An exception that says the call or the database broke is none: a
#      SQLAlchemy or driver error, a TypeError, a KeyError, or one that a library raised.
#   5. Where the method takes the id of anything (an id argument, a mapped row, or an id inside a DTO), the
#      first denied user holds the role elsewhere, on rows of THEIR OWN. On those alone, the act writes. With
#      each id in turn another's, and with each in turn their own and all the rest another's, nothing is
#      written. Of a list of ids, one of theirs beside another's changes no more than theirs alone.
#   6. Each id the method takes, those a DTO declares among them, is given by one of its cases.
#
# ONE CASE PROVES ONE BRANCH. A method that checks only on some of its paths (a second optional argument, a
# status, a kind) passes a case that takes another. Write a case for each path that writes.
#
# HOW TO WIRE IT
#   1) Save as tests/test_core_mutations.py (anywhere under the suite's test root).
#   2) Set the EDIT THIS block. MUTATIONS lists each mutating core method that takes a user id, as
#      "module:Class.method" ("module:function" for a plain one); fw.core_mutation_checks_permission
#      names any that is missing. USER_MODEL is the mapped class the ids name, as "module:Class".
#      CASES_FIXTURE names a fixture (in a conftest) that returns a dict from each entry to a list of async
#      functions with no arguments. Each seeds its rows and returns a dict:
#        "session"    the session the service runs on
#        "service"    the instance, or None for a plain function
#        "actor"      the name of the acting-user parameter
#        "denied"     the ids refused. Where the method takes the id of anything, two at least: first a user
#                     who holds the same role elsewhere (another tenant, another owner's list), then one who
#                     lacks the role here. A check of the role alone lets the first one through, and a check
#                     of the tenant alone the second
#        "allowed"    the id that may
#        "arguments"  the other arguments, as a dict
#        "own"        the arguments that differ when the first denied user acts on rows of their own, as a
#                     dict ({"list_id": theirs.id, "item_id": their_item.id}): every id the method takes.
#                     Left out where it takes none
#   3) AUDIT_TABLES names the tables a refusal records itself in, and nothing else.
#   4) Three settings say what is NOT asked, each with the reason, and the rule lists each one by name:
#        SHARED       {entry: {id: reason}}: an id that is the same row for everybody (a country), or no row of
#                     anybody's (the caller's own login). One inside a DTO is "data.country_id"
#        EVERYWHERE   {entry: reason}: the role holds on every row (an administrator of the whole app), so
#                     nobody holds it elsewhere. Its case has no "own"
#        ANYBODY      {entry: reason}: any signed-in user may do it (follow a public list, sign out), so there
#                     is nobody to refuse. Its case has no "own" and no "denied"
#   5) Keep it in a file pytest collects (`test_*.py`), not a conftest, and add nothing to the EDIT THIS
#      block but its own settings: the rule credits the file only then, and `fw.asserter_current`
#      compares the rest with the released text.
#
# AN OUTBOUND CLIENT (mail, payments) is faked below the app's own client, at its library's transport:
# `Mailer(httpx.AsyncClient(transport=httpx.MockTransport(answer)))`. The app's client is then its own code.
#
# WHAT IT DOES NOT SEE
#   - A write that never passes a SQLAlchemy engine: a cache, a queue, an HTTP call, a COPY on the driver's
#     own connection, or a function a SELECT calls. Nor one a task the method started makes later.
#   - A row named by a key that is not called `id` or `*_id` (`list_key`, a slug): nobody's row is asked for.
#     Name the parameter `list_id`, or have the case deny a user who holds the role elsewhere.
#   - A subclass that replaces the permission check, unless it has an entry of its own.
#   - The ids inside a list of DTOs one by one: they change together, so of two in one element the second may
#     go unchecked.
#   - A patched function, before it raises, further than the method's own module and the app modules and
#     classes that module names.
# An INSERT, UPDATE or DELETE that changed no row is no write. One sent by `executemany`, or inside a WITH,
# counts as a write whatever it changed.
from __future__ import annotations

import copy
import dis
import importlib
import inspect
import re
import sys
import sysconfig
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, get_args, get_type_hints
from unittest.mock import NonCallableMock

import pytest
from sqlalchemy import event
from sqlalchemy import inspect as mapping_of
from sqlalchemy.engine import Engine
from sqlalchemy.exc import NoResultFound, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

# --- EDIT THIS ---------------------------------------------------------------------------------------
# Every mutating core method that takes a user id, as "module:Class.method".
MUTATIONS: tuple[str, ...] = (
    "app.services.core.admin_user_core_service:AdminUserCoreService.create_user",
    "app.services.core.admin_user_core_service:AdminUserCoreService.update_user",
    "app.services.core.admin_user_core_service:AdminUserCoreService.delete_user",
    "app.services.core.admin_user_core_service:AdminUserCoreService.reset_password",
    "app.services.core.admin_user_core_service:AdminUserCoreService.unlock_user",
    "app.services.core.api_audit_core_service:ApiAuditCoreService.log_call",
    "app.services.core.api_token_core_service:ApiTokenCoreService.create_token",
    "app.services.core.api_token_core_service:ApiTokenCoreService.revoke_token",
    "app.services.core.api_token_core_service:ApiTokenCoreService.revoke_all_for_user",
    "app.services.core.auth_core_service:AuthCoreService.create_session",
    "app.services.core.auth_core_service:AuthCoreService.end_held_session",
    "app.services.core.auth_core_service:AuthCoreService.logout_all_sessions",
    "app.services.core.auth_core_service:AuthCoreService.reset_password",
    "app.services.core.maintenance_job_core_service:MaintenanceJobCoreService.cancel",
    "app.services.core.user_core_service:UserCoreService.update_user",
    "app.services.core.user_core_service:UserCoreService.delete_user",
    "app.services.core.user_core_service:UserCoreService.unlock_user",
)
# The mapped class whose rows the user ids name, as "module:Class".
USER_MODEL = "app.models.user_model:User"
# A fixture returning {entry: [async functions, each seeding and returning one case]}.
CASES_FIXTURE = "core_mutation_cases"
# The tables a refusal records itself in, before it raises. Empty for an app that records none.
AUDIT_TABLES: tuple[str, ...] = ()
# What is not asked, each with the reason in a few words; the rule lists each one by name.
# {entry: {id: reason}} for an id that is the same row for everybody.
SHARED: dict[str, dict[str, str]] = {}
# {entry: reason} for an act whose role holds on every row, so that nobody holds it elsewhere.
EVERYWHERE: dict[str, str] = {
    "app.services.core.admin_user_core_service:AdminUserCoreService.update_user": "an active admin manages every user",
    "app.services.core.admin_user_core_service:AdminUserCoreService.delete_user": "an active admin manages every user",
    "app.services.core.admin_user_core_service:AdminUserCoreService.reset_password": "an active admin manages every user",
    "app.services.core.admin_user_core_service:AdminUserCoreService.unlock_user": "an active admin manages every user",
    "app.services.core.auth_core_service:AuthCoreService.reset_password": "an active admin manages every user",
    "app.services.core.user_core_service:UserCoreService.delete_user": "an active admin manages every user",
    "app.services.core.user_core_service:UserCoreService.unlock_user": "an active admin manages every user",
}
# {entry: reason} for an act any signed-in user may do, so that there is nobody to refuse.
ANYBODY: dict[str, str] = {
    "app.services.core.api_audit_core_service:ApiAuditCoreService.log_call": "every request a token let in is recorded, whoever made it",
    "app.services.core.auth_core_service:AuthCoreService.end_held_session": "whoever signs in ends the session their browser holds, proven by its token",
}


# -----------------------------------------------------------------------------------------------------

# what a case raises to skip itself, or to be expected to fail
_DID_NOT_RUN = (pytest.skip.Exception, pytest.xfail.Exception)
_ACTORS = ("actor_id", "current_user_id", "user_id")
_FIELDS = {"session", "service", "actor", "allowed", "arguments"}
_MAY_HAVE = {"denied", "own"}
_ID = re.compile(r"(?:\w+_)?ids?")
# a parameter that names who acted, by another name than the acting user's
_BY = re.compile(r"\w+ed_by(?:_id)?")
# a comment or a quoted text, whichever starts first
_NOT_CODE = re.compile(
    r"/\*.*?\*/|--[^\n]*|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|\$(\w*)\$.*?\$\1\$", re.S
)
_WORD = re.compile(r"[A-Za-z]+")
# what Python and the database raise when a call is wrong: it says nothing of who called
_BROKEN = (
    *(SQLAlchemyError, TypeError, AttributeError, NameError, KeyError, IndexError),
    *(AssertionError, NotImplementedError),
)
# the statements that read, or move within a transaction; any other is a write
_READS = frozenset(
    {"SELECT", "WITH", "VALUES", "TABLE", "SHOW", "SET", "EXPLAIN", "PRAGMA"}
    | {"BEGIN", "START", "SAVEPOINT", "RELEASE", "ROLLBACK", "COMMIT", "LOCK"}
)
# inside a WITH (or under an EXPLAIN): a statement that writes, never `FOR [NO KEY] UPDATE` or a column
_WRITES_INSIDE = re.compile(
    r"(?<!\.)\b(?:INSERT|DELETE|MERGE|INTO)\b|(?<!\.)(?<!\bFOR )(?<!\bKEY )\bUPDATE\b",
    re.I,
)
_COUNTED = ("INSERT", "UPDATE", "DELETE")
_INSERT = re.compile(
    r'\s*INSERT\s+INTO\s+((?:"[^"]+"|\w+)(?:\.(?:"[^"]+"|\w+))*)', re.I
)


def _writes(statement: str) -> bool:
    code = _NOT_CODE.sub(lambda m: "''" if m[0][0] in "'\"$" else " ", statement)
    for part in code.split(";"):
        text = " ".join(part.split())
        first = _WORD.search(text)
        if first is not None and (
            first.group().upper() not in _READS or _WRITES_INSIDE.search(text)
        ):
            return True
    return False


def _records_a_refusal(statement: str) -> bool:
    """One INSERT, into a table AUDIT_TABLES names, and nothing else that writes."""
    m = _INSERT.match(statement)
    if m is None or m[1].replace('"', "").split(".")[-1] not in {
        t.split(".")[-1] for t in AUDIT_TABLES
    }:
        return False
    rest = statement[m.end() :]
    return not _WRITES_INSIDE.search(_NOT_CODE.sub(" ", rest)) and ";" not in rest


class _Sent:
    """The statements that write which a call sent: those that changed a row, or may have; those that
    changed none; and how many rows the first changed."""

    def __init__(self) -> None:
        self.wrote: list[str] = []
        self.idle: list[str] = []
        self.rows = 0

    def __str__(self) -> str:
        return str([s[:200] for s in self.wrote])


@contextmanager
def _recorded() -> Iterator[_Sent]:
    """Every statement that writes, on any engine of this process, while the block runs; a refusal's own
    audit row aside."""
    sent = _Sent()

    def record(
        _conn: Any, _cursor: Any, statement: str, _params: Any, _ctx: Any, _many: Any
    ) -> None:
        if _writes(statement) and not _records_a_refusal(statement):
            sent.wrote.append(" ".join(statement.split()))

    def count(
        conn: Any, cursor: Any, statement: str, params: Any, _ctx: Any, many: Any
    ) -> None:
        text = " ".join(statement.split())
        if text not in sent.wrote:
            return
        # SQLite counts the rows of a RETURNING only once they are read
        known = conn.dialect.name != "sqlite" or "returning" not in statement.lower()
        rows = cursor.rowcount if known else -1
        if rows == 0 and not many and text[:6].upper() in _COUNTED:
            sent.wrote.remove(text)
            sent.idle.append(text)
        # where the driver gives no count, the parameters stand for it: more rows take more of them
        sent.rows += rows if rows >= 0 else len(params or ())

    event.listen(Engine, "before_cursor_execute", record)
    event.listen(Engine, "after_cursor_execute", count)
    try:
        yield sent
    finally:
        event.remove(Engine, "after_cursor_execute", count)
        event.remove(Engine, "before_cursor_execute", record)


def _resolve(pointer: str) -> tuple[Any, str]:
    """(the class or module that owns what the pointer names, its name there)."""
    module, sep, path = pointer.partition(":")
    assert sep and module and path, f"{pointer!r} is not `module:Class.method`"
    owner: Any = importlib.import_module(module)
    *classes, name = path.split(".")
    for c in classes:
        owner = getattr(owner, c)
    return owner, name


async def _run(call: Any, arguments: dict[str, Any]) -> None:
    got = call(**arguments)
    if inspect.isawaitable(got):
        await got


@pytest.fixture
def core_mutation_cases_resolved(request: pytest.FixtureRequest) -> Any:
    """CASES_FIXTURE, resolved at setup (an async fixture cannot be fetched inside the test's running
    event loop)."""
    try:
        return request.getfixturevalue(CASES_FIXTURE)
    except pytest.skip.Exception as e:
        pytest.fail(
            f"{CASES_FIXTURE} skipped ({e}): a case that does not run proves nothing"
        )


def test_core_mutations_are_listed() -> None:
    assert MUTATIONS, (
        "MUTATIONS is empty: list every core mutation that takes a user id"
    )
    assert len(set(MUTATIONS)) == len(MUTATIONS), "MUTATIONS lists an entry twice"
    for name, setting in (
        ("SHARED", SHARED),
        ("EVERYWHERE", EVERYWHERE),
        ("ANYBODY", ANYBODY),
    ):
        assert set(setting) <= set(MUTATIONS), (
            f"{name} names an entry MUTATIONS does not list"
        )
    both = (
        (set(SHARED) & set(EVERYWHERE))
        | (set(SHARED) & set(ANYBODY))
        | (set(EVERYWHERE) & set(ANYBODY))
    )
    assert not both, (
        f"{', '.join(sorted(both))}: one of SHARED, EVERYWHERE and ANYBODY names an entry, not two"
    )
    reasons = [*EVERYWHERE.values(), *ANYBODY.values()]
    reasons += [r for ids in SHARED.values() for r in ids.values()]
    assert all(len(r.split()) > 2 for r in reasons), (
        "SHARED, EVERYWHERE and ANYBODY give each reason in a few words"
    )


def _test_code(module: str | None) -> bool:
    """`module` is neither the app's own nor an installed library's: it is code of the tests."""
    if not module or _of_the_app(module):
        return False
    file = getattr(sys.modules.get(module), "__file__", None)
    if file is None:
        return module == "__main__"
    installed = {sysconfig.get_path(k) for k in ("stdlib", "purelib", "platlib")}
    return not any(Path(file).is_relative_to(d) for d in installed if d)


def _stand_in(x: Any) -> bool:
    """`x` is a mock, or an object, class or function the tests wrote."""
    if isinstance(x, NonCallableMock):
        return True
    f = inspect.unwrap(getattr(x, "__func__", x)) if callable(x) else x
    if inspect.isroutine(f) or inspect.isclass(f):
        return _test_code(getattr(f, "__module__", None))
    return _test_code(type(x).__module__)


def _of_the_app(module: str | None) -> bool:
    app = {p.partition(":")[0].split(".")[0] for p in MUTATIONS}
    return bool(module) and str(module).split(".")[0] in app


def _held(
    x: Any, where: str, seen: set[int], depth: int = 0
) -> Iterator[tuple[str, Any]]:
    """(where it is, the value) of everything `x` holds: its attributes, a collection's items, and for an
    object of the app's the functions its classes run."""
    if id(x) in seen or depth > 5:
        return
    seen.add(id(x))
    yield where, x
    if isinstance(x, dict):
        for k, v in x.items():
            yield from _held(v, f"{where}[{k!r}]", seen, depth + 1)
    elif isinstance(x, list | tuple | set | frozenset):
        for v in x:
            yield from _held(v, f"{where}[…]", seen, depth + 1)
    if not _of_the_app(type(x).__module__):
        return
    for k, v in getattr(x, "__dict__", {}).items():
        yield from _held(v, f"{where}.{k}", seen, depth + 1)
    for cls in type(x).__mro__:
        if _of_the_app(cls.__module__):
            for k, v in vars(cls).items():
                if inspect.isroutine(getattr(v, "__func__", v)) or isinstance(
                    v, NonCallableMock
                ):
                    yield f"{where}.{k}", v


def _in_the_module(module: Any) -> Iterator[tuple[str, Any]]:
    """What the names of `module` are, and what each app module or class among them holds."""
    for k, v in list(vars(module).items()):
        yield f"{module.__name__}.{k}", v
        within = (
            v.__name__
            if inspect.ismodule(v)
            else v.__module__
            if inspect.isclass(v)
            else ""
        )
        if _of_the_app(within):
            for name, x in list(vars(v).items()):
                yield f"{module.__name__}.{k}.{name}", x


def _runs_the_real_code(
    pointer: str, owner: Any, service: Any, arguments: dict[str, Any], session: Any
) -> None:
    module = owner if inspect.ismodule(owner) else sys.modules[owner.__module__]
    seen: set[int] = set()
    held = [
        *_held(service, "service", seen),
        *_held(arguments, "arguments", seen),
        *_in_the_module(module),
    ]
    for where, x in held:
        assert not _stand_in(x), (
            f"{pointer}: {where} is a stand-in ({type(x).__name__}): the refusal must come from the app's "
            "own code. Seed the rows it reads. An outbound client is faked below the app's own, at its "
            "library's transport (httpx.MockTransport)"
        )
        if isinstance(x, AsyncSession | Session):
            assert x in (session, getattr(session, "sync_session", None)), (
                f"{pointer}: {where} is another session than the one the case returns, so what it writes "
                "there is not seen"
            )


def _is_mapped(value: Any) -> bool:
    return mapping_of(type(value), raiseerr=False) is not None


def _fields(value: Any) -> dict[str, Any]:
    """What a DTO (or a dict) holds by name; nothing for a session, a class or a plain value."""
    if isinstance(value, dict):
        return {k: v for k, v in value.items() if isinstance(k, str)}
    if isinstance(value, AsyncSession | Session) or callable(value):
        return {}
    names = [*getattr(value, "__dict__", {}), *getattr(value, "_fields", ())]
    for cls in type(value).__mro__:
        slots = vars(cls).get("__slots__", ())
        names += [slots] if isinstance(slots, str) else slots
    return {n: getattr(value, n) for n in names if n[:2] != "__" and hasattr(value, n)}


def _ids(
    name: str, value: Any, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Any]]:
    """(where, value) of each id in one argument: the id itself, a mapped row, or each one a DTO holds. A
    list of rows or DTOs is one."""
    here = (*path, name)
    if value is None:
        return
    if _is_mapped(value):
        yield here, value
    elif isinstance(value, list | tuple | set | frozenset) and not hasattr(
        value, "_fields"
    ):
        if value and (
            _ID.fullmatch(name) or any(True for v in value for _ in _ids("", v))
        ):
            yield here, value
    elif _ID.fullmatch(name):
        yield here, value
    elif len(here) < 5:
        for k, v in _fields(value).items():
            yield from _ids(k, v, here)


def _declared(
    name: str, kind: Any, path: tuple[str, ...] = ()
) -> Iterator[tuple[str, ...]]:
    """Each id a parameter or field of type `kind` takes: the id itself, a mapped row, or each one a DTO of
    the app's declares, in a list too."""
    here = (*path, name)
    if _ID.fullmatch(name):
        yield here
    elif len(here) < 5:
        kind = getattr(kind, "__value__", kind)  # a `type X = ...` alias
        for part in get_args(kind):
            yield from _declared(name, part, path)
        if inspect.isclass(kind) and mapping_of(kind, raiseerr=False) is not None:
            yield here
        elif inspect.isclass(kind) and _of_the_app(kind.__module__):
            for k, inner in _types_of(kind).items():
                yield from _declared(k, inner, here)


def _types_of(x: Any) -> dict[str, Any]:
    """The type of each field of a class, or of each parameter of a function."""
    fields = getattr(x, "model_fields", None)
    if isinstance(fields, dict):
        return {k: f.annotation for k, f in fields.items()}
    try:
        return get_type_hints(x)
    except NameError:  # a name imported for the type checker alone
        return {}


def _held_ids(
    name: str, value: Any, path: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], bool]]:
    """(where, whether it has a value) of each id an argument holds, inside each item of a list too."""
    here = (*path, name)
    if _ID.fullmatch(name) or (value is not None and _is_mapped(value)):
        yield here, value is not None and value not in ([], (), set())
    elif isinstance(value, list | tuple | set | frozenset) and not hasattr(
        value, "_fields"
    ):
        for v in value:
            yield from _held_ids(name, v, path)
    elif value is not None and len(here) < 5:
        for k, v in _fields(value).items():
            yield from _held_ids(k, v, here)


def _with(value: Any, path: tuple[str, ...], new: Any) -> Any:
    """A copy of `value` whose field at `path` is `new`."""
    if not path:
        return new
    name, *rest = path
    inner = _with(_fields(value)[name], tuple(rest), new)
    if isinstance(value, dict):
        return {**value, name: inner}
    if hasattr(value, "model_copy"):
        return value.model_copy(update={name: inner})
    if hasattr(value, "_replace"):
        return value._replace(**{name: inner})
    out = copy.copy(value)
    object.__setattr__(out, name, inner)  # a frozen dataclass too
    return out


def _frames(tb: TracebackType | None) -> Iterator[TracebackType]:
    while tb is not None:
        yield tb
        tb = tb.tb_next


def _broke(e: BaseException) -> str:
    """Why `e` says that the call or the database broke; "" when the app itself stopped the user."""
    frames = list(_frames(e.__traceback__))
    for f in frames:
        module = f.tb_frame.f_globals.get("__name__", "")
        if module != __name__ and (
            module.startswith("unittest.mock") or _test_code(module)
        ):
            return f"a stand-in in {module} raised it"
    link: BaseException | None = e
    while link is not None:
        # a row or a key that is not there is an answer once the app says so in an exception of its own
        said = link is not e and isinstance(link, LookupError | NoResultFound)
        if (
            isinstance(link, _BROKEN)
            and not said
            and not _of_the_app(type(link).__module__)
        ):
            return f"a {type(link).__name__} says that the call or the database broke"
        link = link.__cause__ or link.__context__
    if _of_the_app(type(e).__module__):
        return ""
    last = frames[-1]
    module = last.tb_frame.f_globals.get("__name__", "")
    # `raise ValueError(...)` in the app's code, and not an `int(x)` there that failed
    op = dis.opname[last.tb_frame.f_code.co_code[last.tb_lasti]]
    if _of_the_app(module) and op == "RAISE_VARARGS":
        return ""
    return f"no `raise` of the app's own code raised it, but a call in {module}"


async def _are_users(pointer: str, session: Any, users: list[Any]) -> None:
    owner, name = _resolve(USER_MODEL)
    model = getattr(owner, name)
    assert inspect.isclass(model) and mapping_of(model, raiseerr=False) is not None, (
        f"USER_MODEL: {USER_MODEL} is not a mapped class"
    )
    for user in users:
        assert await session.get(model, user) is not None, (
            f"{pointer}: {user!r} is no row of {name}: a user who does not exist is refused by any check. "
            "Seed each denied user and the allowed one"
        )


@pytest.mark.parametrize("pointer", MUTATIONS)
async def test_a_core_mutation_refuses_a_denied_user_before_it_writes(
    core_mutation_cases_resolved: Any, pointer: str
) -> None:
    cases = core_mutation_cases_resolved
    assert isinstance(cases, dict) and isinstance(cases.get(pointer), list), (
        f"{CASES_FIXTURE} has no list of cases for {pointer}"
    )
    assert cases[pointer], f"{CASES_FIXTURE} has an empty list for {pointer}"
    owner, name = _resolve(pointer)
    method = getattr(owner, name)
    types = _types_of(method)
    given, taken = set[str](), set[str]()
    for p in inspect.signature(method).parameters:
        taken |= {_dotted(w) for w in _declared(p, types.get(p))}
    for make in cases[pointer]:
        try:
            case = await make()
        except _DID_NOT_RUN as e:
            pytest.fail(f"a case for {pointer} did not run ({e}): it proves nothing")
        assert isinstance(case, dict) and _FIELDS <= set(case) <= _FIELDS | _MAY_HAVE, (
            f"{pointer}: a case is a dict of {', '.join(sorted(_FIELDS))}, and of denied and own where the "
            "method has somebody to refuse"
        )
        given.add(case["actor"])
        for k, v in case["arguments"].items():
            taken |= {_dotted(w) for w in _declared(k, type(v))}
            for where, has in _held_ids(k, v):
                (given if has else taken).add(_dotted(where))
        await _prove(pointer, case)
    shared = set(SHARED.get(pointer, {}))
    unknown = shared - taken - given
    assert not unknown, (
        f"SHARED names {', '.join(sorted(unknown))}, no id that {pointer} takes: "
        f"{', '.join(sorted(taken | given))}"
    )
    missing = sorted(taken - given - shared)
    assert not missing or pointer in ANYBODY, (
        f"{pointer} takes {', '.join(missing)}, and no case gives it: write one that does, or name it in SHARED "
        "with the reason when it is the same row for everybody"
    )


async def _prove(pointer: str, case: dict[str, Any]) -> None:
    owner, name = _resolve(pointer)
    session, service, actor = case["session"], case["service"], case["actor"]
    if inspect.isclass(owner):
        kind = type(service)
        # a base that cannot be built is run through one of the app's own classes, by its own method
        assert kind is owner or (
            issubclass(kind, owner)
            and kind.__module__.split(".")[0] == owner.__module__.split(".")[0]
            and inspect.getattr_static(kind, name)
            is inspect.getattr_static(owner, name)
        ), (
            f"{pointer}: the case's service is a {kind.__name__}, not {owner.__name__} itself"
        )
        assert name not in getattr(service, "__dict__", {}), (
            f"{pointer}: the case's service has a `{name}` of its own set on it"
        )
        call = getattr(service, name)
    else:
        assert service is None, f"{pointer} is a function: its case has no service"
        call = getattr(owner, name)
    arguments = dict(case["arguments"])
    _runs_the_real_code(pointer, owner, service, arguments, session)

    takes = [p for p in inspect.signature(call).parameters if p not in ("self", "cls")]
    acting = [a for a in _ACTORS if a in takes]
    who = [a for a in acting if a != "user_id"] or acting
    named = [p for p in takes if _BY.fullmatch(p)] if "actor_id" not in takes else []
    rename = (
        f". If {' or '.join(f'`{p}`' for p in named)} is who acts, rename it `actor_id`"
        if named
        else ""
    )
    assert actor in who, (
        f"{pointer}: `{actor}` is not its acting user: that is {' or '.join(who) or 'none it names'}{rename}"
    )
    denied, allowed = list(case.get("denied") or ()), case["allowed"]
    if pointer in ANYBODY:
        assert not denied and not case.get("own"), (
            f"{pointer} is in ANYBODY, so its case has no `denied` and no `own`: there is nobody to refuse"
        )
    else:
        assert denied, (
            f"{pointer}: its case denies nobody. If any signed-in user may do it, name the entry in ANYBODY"
        )
        assert allowed not in denied and len(set(denied)) == len(denied), (
            f"{pointer}: the denied users and the allowed one must be different users"
        )
    assert all(type(d) is type(allowed) for d in denied), (
        f"{pointer}: the denied and allowed ids must be of one type"
    )
    arguments.pop(actor, None)
    ids = {w: v for k, a in arguments.items() for w, v in _ids(k, a)}
    own = _own(pointer, case, arguments, ids)

    await session.flush()
    await _are_users(pointer, session, [*denied, allowed])
    idle: list[str] = []
    for user in denied:
        got, sent = await _tried(call, session, {**arguments, actor: user})
        if got is None:
            pytest.fail(
                f"DID NOT RAISE: {pointer} let the denied user {user!r} act{rename}"
            )
        if sent.wrote:
            raise AssertionError(
                f"{pointer} wrote before it refused the denied user ({got!r}): {sent}"
            ) from got
        _is_a_refusal(pointer, got, f"the denied user {user!r}")
        idle += sent.idle

    if own:
        await _checks_each(pointer, call, session, case, arguments, own)

    with _recorded() as after:
        await _run(call, {**arguments, actor: allowed})
        await session.flush()
    assert after.wrote, (
        f"{pointer} wrote nothing for the allowed user, so its refusal of the denied one says nothing "
        "about a write: seed what the call changes"
    )
    # one the owner scopes changes a row for the allowed user; one that changes none for either shows nothing
    unknown = [s[:200] for s in idle if s not in after.wrote]
    assert not unknown, (
        f"{pointer} sent {unknown} before it refused the denied user, and it changes no row for the allowed "
        "one either: seed the row it changes, or check first"
    )


def _is_a_refusal(pointer: str, got: Exception, whom: str) -> None:
    why = _broke(got)
    if why:
        raise AssertionError(
            f"{pointer} stopped {whom} with {got!r}, which is no refusal: {why}. Raise an exception of the "
            "app's own"
        ) from got


async def _tried(
    call: Any, session: Any, arguments: dict[str, Any]
) -> tuple[Exception | None, _Sent]:
    """What the call raised, or None where it returned; and what it sent. What it added or changed and did
    not send yet is a write its caller's commit would keep, so the session is flushed."""
    with _recorded() as sent:
        got = await _outcome(call, arguments)
        if got is None or not _broke(got):
            got = await _outcome(session.flush, {}) or got
    return got, sent


async def _outcome(call: Any, arguments: dict[str, Any]) -> Exception | None:
    try:
        await _run(call, arguments)
    except Exception as e:  # swallowed-exceptions: the caller judges it
        return e
    return None


def _dotted(where: tuple[str, ...]) -> str:
    return ".".join(where)


def _own(
    pointer: str,
    case: dict[str, Any],
    arguments: dict[str, Any],
    ids: dict[tuple[str, ...], Any],
) -> list[tuple[str, ...]]:
    """The ids whose row the first denied user has one of their own of: every id, less the SHARED ones."""
    own = case.get("own")
    if pointer in ANYBODY:
        return []
    if pointer in EVERYWHERE:
        assert not own, (
            f"{pointer} is in EVERYWHERE, so its case has no `own`: nobody holds the role elsewhere"
        )
        return []
    if not ids:
        assert not own, f"{pointer} takes no id, so its case has no `own`"
        return []
    shared = set(SHARED.get(pointer, {}))
    held = [
        w
        for w, v in ids.items()
        if not {_dotted(x) for x, _has in _held_ids(w[-1], v, w[:-1])} <= shared
    ]
    said = ", ".join(_dotted(w) for w in held)
    settings = (
        "If the role holds on every row of the app, name the entry in EVERYWHERE; if any signed-in user may "
        "do it, in ANYBODY"
    )
    assert held, (
        f"{pointer}: SHARED names every id, so nothing shows whose row it is. {settings}"
    )
    assert len(case["denied"]) > 1, (
        f"{pointer} takes {said}: deny a user who holds the same role elsewhere, then one who lacks it here. "
        f"{settings}"
    )
    assert isinstance(own, dict) and own and set(own) <= set(arguments), (
        f"{pointer} takes {said}: `own` gives the arguments for a row of the first denied user's own. {settings}"
    )
    theirs = {w: v for k, a in own.items() for w, v in _ids(k, a)}
    same = [
        _dotted(w)
        for w in held
        if w not in theirs or theirs[w] is ids[w] or theirs[w] == ids[w]
    ]
    assert not same, (
        f"{pointer}: `own` gives no row of the first denied user's own for {', '.join(same)}: seed one, or "
        "name the id in SHARED with the reason when it is the same row for everybody"
    )
    return held


async def _checks_each(
    pointer: str,
    call: Any,
    session: Any,
    case: dict[str, Any],
    arguments: dict[str, Any],
    own: list[tuple[str, ...]],
) -> None:
    """The first denied user, who holds the role on rows of their own, writes on those alone: with another's
    id among them, nothing."""
    user = {case["actor"]: list(case["denied"])[0]}
    theirs = {**arguments, **case["own"], **user}
    others = {w: v for k, a in arguments.items() for w, v in _ids(k, a)}

    def given(where: Iterable[tuple[str, ...]]) -> dict[str, Any]:
        out = dict(theirs)
        for w in where:
            out[w[0]] = _with(out[w[0]], w[1:], others[w])
        return out

    # each id alone another's; then each alone their own, and all the rest another's
    turns = [frozenset({w}) for w in own]
    turns += [frozenset(own) - {w} for w in own]
    for turn in dict.fromkeys(t for t in turns if t):
        names = ", ".join(f"`{_dotted(w)}`" for w in own if w in turn)
        whom = f"a denied user who gives another's {names} beside rows of their own"
        got, sent = await _tried(call, session, given(turn))
        if sent.wrote:
            raise AssertionError(
                f"{pointer} wrote before it checked, for {whom} ({got!r}): {sent}"
                if got is not None
                else f"{pointer} DID NOT RAISE, and wrote, for {whom}, so it does not check whose that is: "
                f"{sent}"
            ) from got
        if got is not None:
            _is_a_refusal(pointer, got, whom)

    mixed: list[tuple[str, int]] = []
    held = {w: v for k, a in theirs.items() for w, v in _ids(k, a)}
    for w in own:
        if isinstance(others[w], list | tuple | set | frozenset):
            for first, then in ((held[w], others[w]), (others[w], held[w])):
                both = type(others[w])([*first, *then])
                one = {**theirs, w[0]: _with(theirs[w[0]], w[1:], both)}
                mixed.append(
                    (
                        _dotted(w),
                        await _rows_of_both(pointer, call, session, one, w, both),
                    )
                )

    got, sent = await _tried(call, session, theirs)
    if got is not None:
        raise AssertionError(
            f"{pointer} refused the first denied user on rows of their own too ({got!r}): give them the "
            "role there. If the role holds on every row of the app, so that nobody holds it elsewhere, "
            "name the entry in EVERYWHERE with the reason"
        ) from got
    assert sent.wrote, (
        f"{pointer} wrote nothing for the first denied user on their own row, so nothing shows they are "
        "a real user who holds the role"
    )
    for name, rows in mixed:
        assert rows <= sent.rows, (
            f"{pointer} changed {rows} rows for a denied user who gives one of their own and another's in one "
            f"`{name}`, and {sent.rows} for their own alone, so it does not check whose each one is"
        )


async def _rows_of_both(
    pointer: str,
    call: Any,
    session: Any,
    arguments: dict[str, Any],
    where: tuple[str, ...],
    both: Any,
) -> int:
    """How many rows the call changes for one list of the user's own and another's; taken back after."""
    whom = f"a denied user who gives one of their own and another's in one `{_dotted(where)}`"
    point = await session.begin_nested()
    try:
        got, sent = await _tried(call, session, arguments)
        if got is None:
            return sent.rows
        if sent.wrote:
            raise AssertionError(
                f"{pointer} wrote before it checked, for {whom} ({got!r}): {sent}"
            ) from got
        _is_a_refusal(pointer, got, whom)
        return 0
    finally:
        if point.is_active:
            await point.rollback()
            for row in both:
                if _is_mapped(row):
                    await session.refresh(row)
