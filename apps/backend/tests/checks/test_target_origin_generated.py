"""Connection strings as their drivers write them, with passwords made of what each
grammar reads as something else: no reading of one shows any of its password.

Each string is right for its own driver and quoted by its rules, so the only thing that
could show the password is this parser taking it for a host or a port.
"""

from __future__ import annotations

import random
from collections.abc import Callable

import pytest
from app.core.target_origin import target_origin

pytestmark = pytest.mark.unit

SECRET = "zq9secretx7"
HOST = "db.lan"
# What a password can hold that some reader ends a value, or begins a key, at.
PIECES = [
    *" ;'\"{}\\=@/?#:,&a1[]\t\n\u00a0\u3000",
    *("''", '""', "}}", "\\'", "://", "//", "%40", "tcp:"),
    *(" host=", " hostaddr=", " port=", ";Server=", ";Data Source=", ";port=", "Pwd="),
]


def _password(pick: random.Random) -> str:
    before = [pick.choice(PIECES) for _ in range(pick.randint(0, 6))]
    after = [pick.choice(PIECES) for _ in range(pick.randint(0, 4))]
    return "".join([*before, SECRET, *after])


def _some(
    pick: random.Random, pairs: list[tuple[str, str]], keep: str
) -> list[tuple[str, str]]:
    """`pairs` in some order, `keep` always among them and each other one often."""
    kept = [pair for pair in pairs if pair[0] == keep or pick.random() < 0.7]
    pick.shuffle(kept)
    return kept


def _libpq(pick: random.Random, password: str) -> str:
    if pick.random() < 0.6:
        escaped = password.replace("\\", "\\\\").replace("'", "\\'")
        quoted = f"'{escaped}'"
    else:
        quoted = "".join(
            f"\\{char}" if char in " \t\n\r\f\v'\\" else char for char in password
        )
    pairs = [
        ("host", HOST),
        ("port", "5432"),
        ("user", "mon"),
        ("password", quoted),
        ("application_name", "'x y'"),
    ]
    spaced = pick.choice(["=", " = "])
    return " ".join(f"{k}{spaced}{v}" for k, v in _some(pick, pairs, "password"))


def _odbc(pick: random.Random, password: str) -> str:
    pairs = [
        ("Driver", "{ODBC Driver 18}"),
        ("Server", pick.choice([f"tcp:{HOST},1433", HOST])),
        ("Uid", pick.choice(["mon", "{m;n}", "m'n", 'm"n', "'m", '"m'])),
        ("Pwd", "{" + password.replace("}", "}}") + "}"),
        ("Database", "app"),
    ]
    return ";".join(f"{k}={v}" for k, v in _some(pick, pairs, "Pwd")) + ";"


def _ado(pick: random.Random, password: str) -> str:
    mark = pick.choice("'\"")
    pairs = [
        (pick.choice(["Data Source", "Server"]), HOST),
        ("User Id", pick.choice(["mon", "{m", "m{n", "'m;n'", "m\\"])),
        ("Password", mark + password.replace(mark, mark * 2) + mark),
        ("Initial Catalog", "app"),
    ]
    return ";".join(f"{k}={v}" for k, v in _some(pick, pairs, "Password"))


def _url(pick: random.Random, password: str) -> str:
    scheme = pick.choice(["postgresql", "mysql", "https", "jdbc:postgresql", "redis"])
    return pick.choice(
        [
            f"{scheme}://mon:{password}@{HOST}:5432/app",
            f"{scheme}://{password}@{HOST}/x",
            f"{scheme}://{HOST}/{password}",
            f"{scheme}://{HOST}?password={password}",
            f"{scheme}://{HOST}:1433;password={password}",
            f"mon:{password}@{HOST}:5432",
        ]
    )


@pytest.mark.parametrize("made_by", [_libpq, _odbc, _ado, _url])
def test_no_password_a_driver_would_take_is_shown(
    made_by: Callable[[random.Random, str], str],
) -> None:
    pick = random.Random(530)
    told: list[tuple[str, str]] = []
    with_host = 0
    for _ in range(20_000):
        written = made_by(pick, _password(pick))
        shown = target_origin(written)
        with_host += HOST in shown
        if SECRET in shown.casefold():
            told.append((written, shown))
    assert told[:3] == []
    # The control: it is no parser that hides everything.
    assert with_host > 2_000
