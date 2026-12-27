"""What the mask of a failed job's log hides, what it leaves, and how long it takes."""

from __future__ import annotations

import time

import pytest
from app.core.job_log_mask import mask_log
from app.core.job_output import output_to_send, without_links

pytestmark = pytest.mark.unit

SECRET = "S3cr3tValue99"


@pytest.mark.parametrize(
    "line",
    [
        f"Command '['mysqldump', '--password', '{SECRET}', 'db']' returned non-zero",
        f'["mysqldump", "--password", "{SECRET}", "db"]',
        f"level=error authorization=Basic {SECRET} msg=refused",
        f"authorization = Digest {SECRET}",
        f"authorization:Basic {SECRET}",
        f'password := "{SECRET}"',
        f'{{"level": "error", "password":"ab\\"{SECRET}", "msg": "x"}}',
        f"token:{SECRET}",
        f"+ curl -H 'X-Api-Key:{SECRET}' https://a.example.com/x",
        f"CREATE USER bob IDENTIFIED WITH mysql_native_password BY '{SECRET}'",
        f'ALTER USER bob IDENTIFIED BY "{SECRET}"',
        # Written in two, or a scan for secrets finds one.
        "+ curl -ubob" + f":{SECRET} https://a.example.com",
        f"dial bob:{SECRET}@tcp(db:3306)/app: connection refused",
        f"dsn=bob:{SECRET}@unix(/run/db.sock)/app",
        f"password: 'it''s-{SECRET}'",
        f"app.key: {SECRET}",
        f"borg: sent authorization: Basic {SECRET}",
        f"got cookie: a={SECRET}; b={SECRET}",
        f"odbc: Driver=x;Server=db;Uid=u;Pwd=my {SECRET};",
        *(
            f"{start}{SECRET}{'a' * 30}"
            for start in (
                "sk-proj-",
                "sk-",
                "glrt-",
                "dckr_pat_",
                "pypi-",
                f"SG.{'b' * 12}.",
            )
        ),
    ],
)
def test_a_form_of_a_credential_is_hidden(line: str) -> None:
    masked = mask_log(line)
    assert SECRET not in masked and "***" in masked


@pytest.mark.parametrize(
    "line",
    [
        "rsync: key=7 copied 12 files, write failed: No space left on device; exit 11",
        "server.key: No space left on device",
        "borg authorization: repository is locked, No space left on device",
        "cp: cannot stat 'secrets': No space left on device",
        "auth:443: No space left on device",
        "tokens:12 copied, No space left on device",
    ],
)
def test_the_reason_on_the_line_is_left(line: str) -> None:
    """In the text kept, and in what the alert makes of it."""
    masked = mask_log(line)
    assert "No space left on device" in masked
    assert "No space left on device" in (output_to_send(masked) or "")


@pytest.mark.parametrize(
    "text",
    [
        " " * 8190 + "!",
        "\t" * 8190 + "!",
        "+ " * 4096,
        "token:" * 1365,
        "a:" * 4096 + "@tcp(",
        '"--a", ' * 1170,
        "identified with a " * 455,
        "authorization=" * 585,
        "'token': " * 910,
    ],
    ids=lambda text: repr(text[:12]),
)
def test_hostile_text_takes_no_time(text: str) -> None:
    """It is masked on the event loop, for whoever holds the address."""
    best = 9.0
    for _ in range(3):
        began = time.perf_counter()
        without_links(output_to_send(mask_log(text)) or "")
        best = min(best, time.perf_counter() - began)
    assert best < 0.2


@pytest.mark.parametrize(
    "said",
    [
        "evil.example.com:8443/login",
        "evil.example.com?x=1",
        "192.0.2.1/login",
        "\u043f\u0440\u0438\u043c\u0435\u0440.\u0440\u0444/login",
        "evil.xn--p1ai/login",
    ],
)
def test_an_address_without_its_scheme_is_no_link(said: str) -> None:
    host = said.partition("/")[0].partition(":")[0].partition("?")[0]
    assert host not in without_links(said)
