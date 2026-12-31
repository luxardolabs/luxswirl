"""The settings of an agent that watches its server: read once, out of the environment,
hidden everywhere, and refused by name when they cannot work."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from app import main as agent_main
from app.agent.emergency_settings import (
    CHECKS_VARIABLE,
    FROM_VARIABLE,
    HOST_VARIABLE,
    PASSWORD_VARIABLE,
    PORT_VARIABLE,
    SECRET_VARIABLE,
    SECURITY_VARIABLE,
    TEST_VARIABLE,
    TO_VARIABLE,
    URL_VARIABLE,
    USER_VARIABLE,
    VARIABLES,
    MailSettings,
    take_settings,
)
from app.shared.log_redaction import scrub_text

pytestmark = pytest.mark.unit

SECRET = "a-shared-secret-of-the-webhook"
PASSWORD = "abcd-efgh-ijkl-mnop"
USER = "send-only@login.example"
PATH = "/hooks/T0001/B0002/zq7-credential-in-the-path"
MAIL = {
    HOST_VARIABLE: "smtp.example.com",
    FROM_VARIABLE: "luxswirl@example.com",
    TO_VARIABLE: "me@example.com",
}


@pytest.fixture(autouse=True)
def _none_set(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)


def _set(monkeypatch: pytest.MonkeyPatch, settings: dict[str, str]) -> None:
    for name, value in settings.items():
        monkeypatch.setenv(name, value)


def _mail(monkeypatch: pytest.MonkeyPatch, **over: str) -> MailSettings:
    _set(monkeypatch, MAIL | over)
    settings = take_settings()
    assert settings is not None and settings.mail is not None
    return settings.mail


def test_it_is_off_until_a_way_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    assert take_settings() is None
    _set(monkeypatch, dict.fromkeys(VARIABLES, ""))
    assert take_settings() is None


def test_what_the_agent_starts_is_not_given_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(
        monkeypatch,
        MAIL
        | {
            URL_VARIABLE: f"https://hooks.example{PATH}",
            SECRET_VARIABLE: SECRET,
            CHECKS_VARIABLE: " Shop, ,Mail ",
            USER_VARIABLE: USER,
            PASSWORD_VARIABLE: PASSWORD,
        },
    )
    settings = take_settings()
    assert settings is not None
    assert settings.checks == {"Shop", "Mail"}
    assert not [name for name in VARIABLES if name in os.environ]
    held = subprocess.run(
        [sys.executable, "-c", "import os; print(dict(os.environ))"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for hidden in (SECRET, PATH, PASSWORD, USER):
        assert hidden not in held
        assert hidden not in repr(settings)
        assert hidden not in scrub_text(f"it said {hidden} there")
    assert take_settings() is None


@pytest.mark.parametrize(
    ("given", "port", "security"),
    [
        ({}, 587, "starttls"),
        ({PORT_VARIABLE: "465"}, 465, "ssl"),
        ({PORT_VARIABLE: "2525"}, 2525, "starttls"),
        ({SECURITY_VARIABLE: "SSL"}, 465, "ssl"),
        ({SECURITY_VARIABLE: "none", HOST_VARIABLE: "10.1.2.3"}, 25, "none"),
    ],
)
def test_the_port_and_the_security_follow_each_other(
    monkeypatch: pytest.MonkeyPatch, given: dict[str, str], port: int, security: str
) -> None:
    mail = _mail(monkeypatch, **given)
    assert (mail.port, mail.security) == (port, security)


def test_several_recipients_and_a_name_with_a_comma(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set(monkeypatch, MAIL | {TO_VARIABLE: "a@x.example, b@x.example,a@x.example"})
    monkeypatch.setenv(CHECKS_VARIABLE, '["Shop, front", "Mail"]')
    monkeypatch.setenv(TEST_VARIABLE, "0")
    settings = take_settings()
    assert settings is not None and settings.mail is not None
    assert settings.mail.to == ("a@x.example", "b@x.example")
    assert settings.checks == {"Shop, front", "Mail"}
    assert settings.test_every_days == 0


HOOK = {URL_VARIABLE: "https://hooks.example/zq7-credential"}


@pytest.mark.parametrize(
    ("given", "named"),
    [
        ({CHECKS_VARIABLE: "Shop"}, URL_VARIABLE),
        ({SECRET_VARIABLE: "zq7-credential"}, URL_VARIABLE),
        (HOOK | {CHECKS_VARIABLE: " , "}, CHECKS_VARIABLE),
        (HOOK | {CHECKS_VARIABLE: '["Shop"'}, CHECKS_VARIABLE),
        (HOOK | {CHECKS_VARIABLE: "[1]"}, CHECKS_VARIABLE),
        (HOOK | {TEST_VARIABLE: "weekly"}, TEST_VARIABLE),
        (HOOK | {TEST_VARIABLE: "-1"}, TEST_VARIABLE),
        (HOOK | {TEST_VARIABLE: "366"}, TEST_VARIABLE),
        ({URL_VARIABLE: "http://hooks.example/zq7-credential"}, URL_VARIABLE),
        ({URL_VARIABLE: "ftp://hooks.example/zq7-credential"}, URL_VARIABLE),
        ({URL_VARIABLE: "hooks.example/zq7-credential"}, URL_VARIABLE),
        ({URL_VARIABLE: "https://"}, URL_VARIABLE),
        ({URL_VARIABLE: "https://hooks.example:port/zq7-credential"}, URL_VARIABLE),
        ({PASSWORD_VARIABLE: "zq7-credential"}, HOST_VARIABLE),
        (HOOK | {TO_VARIABLE: "me@example.com"}, HOST_VARIABLE),
        (MAIL | {HOST_VARIABLE: "smtp://smtp.example.com"}, HOST_VARIABLE),
        (MAIL | {PORT_VARIABLE: "0"}, PORT_VARIABLE),
        (MAIL | {PORT_VARIABLE: "65536"}, PORT_VARIABLE),
        (MAIL | {PORT_VARIABLE: "²"}, PORT_VARIABLE),
        (MAIL | {SECURITY_VARIABLE: "tls"}, SECURITY_VARIABLE),
        (MAIL | {SECURITY_VARIABLE: "none"}, SECURITY_VARIABLE),
        (MAIL | {PASSWORD_VARIABLE: "zq7-credential"}, USER_VARIABLE),
        (MAIL | {USER_VARIABLE: "zq7-credential"}, PASSWORD_VARIABLE),
        (MAIL | {FROM_VARIABLE: ""}, FROM_VARIABLE),
        (MAIL | {FROM_VARIABLE: "a@x.example,b@x.example"}, FROM_VARIABLE),
        (MAIL | {FROM_VARIABLE: "Lux <a@x.example>"}, FROM_VARIABLE),
        (MAIL | {TO_VARIABLE: " , "}, TO_VARIABLE),
        (MAIL | {TO_VARIABLE: "nobody"}, TO_VARIABLE),
        (MAIL | {TO_VARIABLE: "a@x.example\r\nBcc: b@x.example"}, TO_VARIABLE),
    ],
)
async def test_settings_that_cannot_work_stop_the_start_by_name(
    given: dict[str, str],
    named: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _set(monkeypatch, given)
    monkeypatch.setenv("LUXSWIRL_AUTH_KEY", "k")
    monkeypatch.setattr(sys, "argv", ["luxswirl-agent", "--validate-only"])
    assert await agent_main.main() == 1
    assert named in caplog.text
    assert "zq7-credential" not in caplog.text


def test_a_changed_password_is_told_from_the_old_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def print_of(password: str, salt: bytes) -> str:
        _set(monkeypatch, MAIL | {USER_VARIABLE: USER, PASSWORD_VARIABLE: password})
        settings = take_settings()
        assert settings is not None
        return settings.fingerprint(salt)

    assert print_of(PASSWORD, b"1" * 16) == print_of(PASSWORD, b"1" * 16)
    assert print_of(PASSWORD, b"1" * 16) != print_of(PASSWORD + "x", b"1" * 16)
    assert print_of(PASSWORD, b"1" * 16) != print_of(PASSWORD, b"2" * 16)


def test_an_address_of_a_scheme_alone_is_not_hidden_in_every_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(URL_VARIABLE, "wxyz-a-scheme://")
    with pytest.raises(ValueError, match=URL_VARIABLE):
        take_settings()
    line = "GET wxyz-a-scheme://prom.example/ answered 200"
    assert scrub_text(line) == line


def test_a_password_that_ends_as_a_scheme_does_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PASSWORD_VARIABLE, "qrst-a-password://")
    with pytest.raises(ValueError, match="LUXSWIRL_EMERGENCY_SMTP_"):
        take_settings()
    assert "qrst-a-password" not in scrub_text("AUTH qrst-a-password:// refused")
