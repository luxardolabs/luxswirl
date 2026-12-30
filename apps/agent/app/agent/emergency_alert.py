"""An agent's own alert, sent straight to a webhook while its server is out of reach.

While the server is down nobody hears of anything else, since alerts are the server's
to send. So an agent told of a webhook in its environment posts there when a check it
was told to watch fails and the server cannot be reached: a report whose every attempt
failed, the last for want of a connection or with a proxy's word that it finds no server
behind it, and none answered by the server (`server_found`). A check is told of at most once in `ALERT_AGAIN_SECONDS`, and once more when it
passes again, whether or not the server is back by then.

What was told is kept in memory alone. The address and the secret are credentials: they
are taken out of the environment as they are read, so no process the agent starts is
given them, are in no config, result or report, and are hidden in every log line.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.agent.http_client import is_servers_error
from app.checks._lookups import TARGET_LOOKUPS
from app.shared import ssrf
from app.shared.check_error import CheckFailureKind, shown_kind
from app.shared.credential_mask import mask_url_paths
from app.shared.log_redaction import hide_in_logs, scrub_text
from app.shared.logger import get_logger
from app.shared.playwright_names import EXCEPTION_NAMES
from app.shared.ssrf_http import VettedTransport
from app.shared.url_security import is_internal_destination

logger = get_logger("luxswirl.agent.emergency_alert")

URL_VARIABLE = "LUXSWIRL_EMERGENCY_WEBHOOK_URL"
SECRET_VARIABLE = "LUXSWIRL_EMERGENCY_WEBHOOK_SECRET"
CHECKS_VARIABLE = "LUXSWIRL_EMERGENCY_CHECKS"
SIGNATURE_HEADER = "X-LuxSwirl-Signature"

# How long after a check was told of it may be told of again.
ALERT_AGAIN_SECONDS = 15 * 60
# How long after the webhook did not take a message the same one is tried again.
TRY_AGAIN_SECONDS = 60
# The longest one post may take, its name's lookup included.
POST_SECONDS = 10.0
# The most of a check's error a message carries.
_LONGEST_ERROR = 1000
# A path or query as short as this is a word log lines hold for other reasons.
_SHORTEST_HIDDEN_PATH = 16
# What a proxy answers for a server it cannot reach, or that does not answer it.
_NO_SERVER_BEHIND = frozenset({502, 503, 504})


@dataclass(frozen=True)
class EmergencySettings:
    """Where to post, and which checks to post of."""

    url: str = field(repr=False)
    secret: str | None = field(repr=False)
    checks: frozenset[str]


def take_settings() -> EmergencySettings | None:
    """The settings the environment holds, taken out of it; None when there are none.

    Raises:
        ValueError: They cannot be used; it names the variable, never its value.
    """
    url, secret, checks = (
        os.environ.pop(name, "").strip()
        for name in (URL_VARIABLE, SECRET_VARIABLE, CHECKS_VARIABLE)
    )
    if not (url or secret or checks):
        return None
    hide_in_logs([value for value in (url, secret) if value])
    if not url:
        raise ValueError(f"{URL_VARIABLE} is empty: there is no webhook to post to")
    _require_usable(url)
    names = _names(checks)
    if not names:
        raise ValueError(f"{CHECKS_VARIABLE} is empty: it names no check to post of")
    return EmergencySettings(url=url, secret=secret or None, checks=names)


def _names(text: str) -> frozenset[str]:
    """The check names in `text`: separated by commas, or a JSON list, for a name that
    holds a comma."""
    if text.startswith("["):
        try:
            listed = json.loads(text)
        except ValueError:
            listed = None
        if not isinstance(listed, list) or not all(isinstance(n, str) for n in listed):
            raise ValueError(f"{CHECKS_VARIABLE} is no JSON list of check names")
    else:
        listed = text.split(",")
    return frozenset(name.strip() for name in listed if name.strip())


def _require_usable(url: str) -> None:
    """Refuse an address the agent could not post to, or would post to in plain text
    across the internet.

    Raises:
        ValueError: As `take_settings`.
    """
    try:
        host, scheme = httpx.URL(url).host, httpx.URL(url).scheme
    except httpx.InvalidURL:
        host = scheme = ""
    if scheme not in ("http", "https") or not host:
        raise ValueError(f"{URL_VARIABLE} is no http or https URL")
    if scheme == "http" and not is_internal_destination(host):
        raise ValueError(
            f"{URL_VARIABLE} must be an https URL: plain http is for this machine's "
            "own networks"
        )
    parts = urlsplit(url)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    if len(path) >= _SHORTEST_HIDDEN_PATH:
        # What a client logs without the scheme and host is as good as the address.
        hide_in_logs([path])


@dataclass
class _Watched:
    """What is known of one check with a listed name."""

    # What a message calls it.
    name: str

    # Its newest result, and whether that is to be told of.
    newest: dict[str, Any] | None = None
    due: bool = False
    # When the run of failures it is in began, as far as this agent knows.
    failing_since: float | None = None
    # When it was last told down, and whether its passing again is still to be told.
    told_at: float | None = None
    owes_end: bool = False
    # When the webhook last did not take a message.
    refused_at: float | None = None

    def take(self, result: dict[str, Any]) -> None:
        """Have `result` as its newest."""
        if result["success"]:
            self.failing_since = None
        elif self.failing_since is None:
            self.failing_since = result["timestamp"]
        self.newest = result

    def judge(self, *, unreachable: bool) -> None:
        """Set whether its newest result is to be told of now."""
        now = time.monotonic()
        if self.newest is None or _within(self.refused_at, TRY_AGAIN_SECONDS, now):
            self.due = False
        elif self.newest["success"]:
            self.due = self.owes_end
        else:
            self.due = unreachable and not _within(
                self.told_at, ALERT_AGAIN_SECONDS, now
            )


def _within(then: float | None, seconds: float, now: float) -> bool:
    return then is not None and now - then < seconds


class EmergencyAlerts:
    """Tells the webhook of the listed checks, as the reporter hands it each batch."""

    def __init__(self, settings: EmergencySettings, config: dict[str, Any]) -> None:
        self._settings = settings
        # Read as a message is made: a registration changes the agent's id.
        self._config = config
        # By the check's id: a name is one check's among its own agent's alone, and
        # this agent may run another's.
        self._watched: dict[str, _Watched] = {}
        self._cut_since: datetime | None = None
        self._not_run: frozenset[str] = frozenset()
        self._client: httpx.AsyncClient | None = None
        self._telling: asyncio.Task[None] | None = None

    def runs(self, names: Iterable[str]) -> None:
        """Say in the log which listed checks this agent does not run, once for each
        change: a name mistyped would otherwise be found out in the outage."""
        not_run = self._settings.checks - set(names)
        if not_run and not_run != self._not_run:
            logger.warning(
                "Emergency alerts are set for checks this agent does not run",
                extra={"check_names": sorted(not_run)},
            )
        self._not_run = not_run

    def note(self, results: Iterable[dict[str, Any]], *, unreachable: bool) -> None:
        """Judge the listed checks in a batch the server answered, or (`unreachable`)
        could not be reached with. What is to be told is posted by a task of its own:
        the results are sent or stored meanwhile."""
        if not unreachable:
            self._cut_since = None
        elif self._cut_since is None:
            self._cut_since = datetime.now(UTC)
        for result in results:
            watched = self._of(result)
            if watched is None or (
                watched.newest is not None
                and result["timestamp"] < watched.newest["timestamp"]
            ):
                continue
            watched.take(result)
            watched.judge(unreachable=unreachable)
        if self._next_due() and (self._telling is None or self._telling.done()):
            self._telling = asyncio.create_task(self._tell_all_due())

    def _of(self, result: dict[str, Any]) -> _Watched | None:
        """What is known of the check `result` is of; None when it is not listed. One
        renamed since it was told down still owes its end, under the name it had."""
        name = str(result.get("display_name"))
        check_id = str(result.get("check_id"))
        if name in self._settings.checks:
            listed = self._watched.setdefault(check_id, _Watched(name))
            listed.name = name
            return listed
        known = self._watched.get(check_id)
        return known if known and known.owes_end and result["success"] else None

    async def aclose(self) -> None:
        """Stop, telling nothing more."""
        if self._telling is not None:
            self._telling.cancel()
            await asyncio.gather(self._telling, return_exceptions=True)
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _next_due(self) -> tuple[_Watched, dict[str, Any]] | None:
        for watched in self._watched.values():
            if watched.due and watched.newest is not None:
                return watched, watched.newest
        return None

    async def _tell_all_due(self) -> None:
        """Tell of each check that is due, one at a time."""
        while due := self._next_due():
            watched, result = due
            name = watched.name
            passed = bool(result["success"])
            watched.due = False
            taken = await self._post(self._message(name, result, watched.failing_since))
            if not taken:
                watched.refused_at = time.monotonic()
                # One that came as this was refused waits like any other.
                watched.due = False
                logger.warning(
                    "The emergency webhook took no message",
                    extra={"check_name": name, "is_recovery": passed},
                )
                continue
            logger.info(
                "Told the emergency webhook of a check",
                extra={"check_name": name, "is_recovery": passed},
            )
            watched.refused_at = None
            watched.owes_end = not passed
            if not passed:
                watched.told_at = time.monotonic()
            if watched.newest is not result:
                # It came as this was told: only the end is ever due so soon.
                watched.judge(unreachable=False)

    def _message(
        self, name: str, result: dict[str, Any], failing_since: float | None
    ) -> dict[str, Any]:
        """The body: the fields a webhook provider of the server's sends, as far as an
        agent knows them, and a sentence."""
        passed = bool(result["success"])
        agent = self._config.get("agent_name")
        error = _shown_error(result)[:_LONGEST_ERROR]
        began = None
        if not passed and failing_since is not None:
            began = datetime.fromtimestamp(failing_since, UTC)
        said = "is up again" if passed else "is DOWN"
        if began:
            said += f" since {began:%Y-%m-%d %H:%M} UTC"
        since = self._cut_since.isoformat() if self._cut_since else None
        told = f"{name} {said}, seen by the agent {agent}"
        if error and not passed:
            told += f": {error}"
        if since:
            told += ". The LuxSwirl server cannot be reached from there"
        return {
            "source": "luxswirl-agent",
            "text": told,
            "check_id": str(result.get("check_id") or ""),
            "check_name": name,
            "check_type": result.get("check_type"),
            "target": _hosts(result),
            "agent_id": str(self._config.get("agent_id") or ""),
            "agent_name": agent,
            "status": "success" if passed else "error",
            "success": passed,
            "is_recovery": passed,
            "latency_ms": result.get("latency_ms"),
            "timestamp": datetime.fromtimestamp(result["timestamp"], UTC).isoformat(),
            "error_message": None if passed else error or None,
            "failing_since": began.isoformat() if began else None,
            "server_unreachable_since": since,
        }

    async def _post(self, message: dict[str, Any]) -> bool:
        """Whether the webhook took `message`, or may have: one sent whole and not
        answered in time is not sent again."""
        body = json.dumps(message).encode()
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "LuxSwirl-Agent/1.0",
        }
        if self._settings.secret is not None:
            headers[SIGNATURE_HEADER] = signature(self._settings.secret, body)
        given = False

        async def note_step(step: str, _: dict[str, Any]) -> None:
            nonlocal given
            given = given or step.endswith("send_request_body.complete")

        # swallowed-exceptions: said in the log by its type alone, since its text can
        # quote the address; the caller tries again.
        try:
            async with (
                asyncio.timeout(POST_SECONDS),
                self._open_client().stream(
                    "POST",
                    self._settings.url,
                    content=body,
                    headers=headers,
                    extensions={"trace": note_step},
                ) as response,
            ):
                if response.is_success:
                    return True
                logger.warning(
                    "The emergency webhook refused a message",
                    extra={"status_code": response.status_code},
                )
                return False
        except Exception as error:
            logger.warning(
                "The emergency webhook did not answer",
                extra={"error_type": type(error).__name__, "request_sent": given},
            )
            return given and isinstance(error, TimeoutError | httpx.TimeoutException)

    def _open_client(self) -> httpx.AsyncClient:
        """The one client, opened at the first message. Its lookups run on the checks'
        threads, never where the agent resolves its server, and it never dials a cloud
        metadata address. A private one it does, whatever the server's settings: the
        address is the word of whoever runs this agent."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=VettedTransport(
                    verify=True,
                    allowed=ssrf.allowed_addresses,
                    lookups=TARGET_LOOKUPS,
                    address_seconds=POST_SECONDS / 3,
                    keepalive=0,
                ),
                timeout=POST_SECONDS,
            )
        return self._client


def signature(secret: str, body: bytes) -> str:
    """The signature header of `body`, sent now: the time, and an HMAC-SHA256 over it, a
    full stop and the body, so a message kept by somebody is known by its age."""
    at = str(int(time.time()))
    signed = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256)
    return f"t={at},v1={signed.hexdigest()}"


def _hosts(result: dict[str, Any]) -> str | None:
    """The hosts a result's target names, and nothing else of it: the rest can hold a
    credential. What names no host with certainty is not shown."""
    target = str(result.get("target") or "")
    if "://" not in target and re.search(r"[@=\s]", target):
        return "***"
    database = result.get("check_type") in ("mysql", "postgres")
    try:
        return ", ".join(ssrf.extract_hosts(target, database=database)) or None
    except ssrf.UnallowableTargetError:
        return None


def server_found(outcome: httpx.Response | Exception) -> bool | None:
    """What one attempt to report says of the server: True when it was there, as an
    answer says, whatever it answers; False when no connection could be made, or a proxy
    answered in its place that it is not there; None when a connection was made and lost,
    which says neither.

    A 502, 503 or 504 is a proxy's unless it is in the server's own error envelope: the
    server that says it is busy is there. Of a report's attempts, one True is the last
    word, wherever it came: the server was there a moment ago and has its own alerts.
    With none, the last attempt decides, so a 502 and then a connection refused, or the
    other way round, are both a server out of reach."""
    if isinstance(outcome, httpx.Response):
        return outcome.status_code not in _NO_SERVER_BEHIND or is_servers_error(outcome)
    if isinstance(outcome, httpx.ConnectError | httpx.ConnectTimeout):
        return False
    return None


def _shown_error(result: dict[str, Any]) -> str:
    """A result's error for a reader who may not be allowed the check whole, since
    nobody knows who reads the webhook: what a viewer of the server is shown.

    The label of the kind the check named, since the error's text quotes what the target
    answered; a script's is the type of what failed alone, as it quotes the pages the
    script opened. One with neither has its target and each URL cut to the host, then
    every credential masked."""
    error = str(result.get("error") or "")
    if not error:
        return error
    label = shown_kind(result.get("error_kind"))
    metrics = result.get("metrics")
    section = metrics.get("synthetic") if isinstance(metrics, dict) else None
    if result.get("check_type") == "synthetic" or section is not None:
        if result.get("error_kind") == CheckFailureKind.AGENT_NO_PROCESS and label:
            return label
        kind = section.get("error_type") if isinstance(section, dict) else None
        said = "Synthetic check failed"
        return f"{said}: {kind}" if str(kind) in EXCEPTION_NAMES else said
    if label:
        return label
    if target := str(result.get("target") or ""):
        scheme, url, _ = target.partition("://")
        shown = _hosts(result) or "***"
        # A longer URL goes on after it, and is cut below as the URL it still is.
        error = error.replace(target, f"{scheme}://{shown}/..." if url else shown)
    return mask_url_paths(scrub_text(error))
