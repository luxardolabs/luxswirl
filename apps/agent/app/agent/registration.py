"""
Agent registration and authentication management.

Handles agent registration with the server and API key recovery.
"""

import asyncio
import math
import os
import time
from typing import Any
from uuid import UUID

import httpx

from app.agent import server_api
from app.agent.address import configured_address
from app.agent.credentials import AgentCredentials
from app.agent.http_client import (
    is_marked_refusal,
    refuses_recovery_secret,
    refuses_registration_key,
    server_client,
)
from app.agent.install_key import EncryptionKeyError
from app.core.telemetry import create_client_span
from app.shared.agent_protocol import response_data
from app.shared.logger import get_logger

logger = get_logger("luxswirl.agent.registration")


# Seconds to wait after a 429 that names no usable Retry-After.
_DEFAULT_RETRY_AFTER = 60.0


# How soon a recovery may follow the one before it: a key recovered again
# within this many seconds of the last was taken by another copy of this agent
# (a cloned host holding the same credentials), and each recovery regenerates
# the key the other copy holds. The wait doubles each time, from the first
# to the last value, so two copies settle into one recovery an hour.
_RECOVERY_REPEAT_WINDOW = 3600.0
_MIN_RECOVERY_GAP = 60.0

# How long a failed re-registration (after a revoke) waits before the next,
# and the first wait between re-registrations after the server answers 404.
_REGISTER_AGAIN_WAIT = 300.0

# The longest wait between re-registrations after 404s: the wait doubles from
# _REGISTER_AGAIN_WAIT up to this.
_FORGOTTEN_WAIT_CAP = 3600.0
# A 404 this long after the last re-registration is a new event (the agent
# deleted again), answered at once with the wait back at _REGISTER_AGAIN_WAIT.
_FORGOTTEN_QUIET = 2 * _FORGOTTEN_WAIT_CAP


def _monotonic() -> float:
    """The clock the re-registration schedule runs on."""
    return time.monotonic()


# The longest a 429 can hold recovery back: a value past it (or one that is
# not a finite number) comes from something other than this server, and must
# not strand the agent until it restarts.
_MAX_RETRY_AFTER = 3600.0


def _retry_after(response: httpx.Response) -> float:
    """The seconds a 429 asks the agent to wait: its Retry-After in seconds,
    between 1 and an hour, or a minute when it names no usable number."""
    try:
        seconds = float(response.headers.get("Retry-After", ""))
    except ValueError:
        return _DEFAULT_RETRY_AFTER
    if not math.isfinite(seconds):
        return _DEFAULT_RETRY_AFTER
    return min(max(1.0, seconds), _MAX_RETRY_AFTER)


class AgentRegistration:
    """Handles agent registration and key management."""

    def __init__(self, config: dict[str, Any], credentials: AgentCredentials):
        """
        Initialize registration manager.

        Args:
            config: Agent configuration
            credentials: Agent credentials manager
        """
        self.config = config
        self.credentials = credentials
        self.logger = logger
        # A recovery whose registration key the server refused (its marked
        # refusal) cannot succeed until the agent is reconfigured and
        # restarted; one it rate-limited (429) waits out its Retry-After, and
        # one refused unmarked (not the server's) waits a minute. Either way the agent stops asking every heartbeat, so it
        # never spends the recover-key budget its address shares with others.
        self._recovery_refused = False
        self._recovery_not_before = 0.0
        # When the last recovery succeeded (monotonic), and the wait it set
        # before the next: see _RECOVERY_REPEAT_WINDOW.
        self._last_recovered: float | None = None
        self._recovery_gap = 0.0
        # Set when recover-key, asked after a heartbeat refused the secret,
        # was refused by the server itself; and when registering again may
        # next be tried after a failed attempt.
        self._secret_refused = False
        self._register_again_not_before = 0.0
        # Re-registration after the server answered 404 (it has no such agent):
        # one at a time, the first at once, the next not before
        # _forgotten_not_before, each wait twice the last up to the cap.
        self._forgotten_lock = asyncio.Lock()
        self._forgotten_last: float | None = None
        self._forgotten_wait = _REGISTER_AGAIN_WAIT
        self.hostname: str | None = None  # Will be set by caller

    def registration_key(self) -> str | None:
        """The registration key: `registration_key`, kept apart by the agent
        because `auth_key` becomes its own key once it has one, else
        `auth_key` (a config that never held an agent key)."""
        if "registration_key" in self.config:
            key: str | None = self.config["registration_key"]
            return key
        auth_key: str | None = self.config.get("auth_key")
        return auth_key

    @property
    def secret_refused(self) -> bool:
        """Whether recover-key refused the recovery secret as void (a revoke)
        and the agent has not registered again since."""
        return self._secret_refused

    def _hold_back_repeated_recovery(self, *, replaced_shown_key: bool) -> None:
        """Hold the next recovery back when this one followed another soon.

        One that replaced a key a person was shown (`replaced_shown_key`, the
        server's word) answers an operator's regenerate, and says nothing of
        another copy. Any other key recovered again within `_RECOVERY_REPEAT_WINDOW` of the last was
        most likely taken by another copy of this agent; each recovery
        replaces the other copy's key, so without a wait the two would trade
        it at every heartbeat. The wait starts at `_MIN_RECOVERY_GAP` and
        doubles up to the window.
        """
        now = time.monotonic()
        if replaced_shown_key:
            self._last_recovered = now
            return
        if (
            self._last_recovered is not None
            and now - self._last_recovered < _RECOVERY_REPEAT_WINDOW
        ):
            self._recovery_gap = min(
                max(self._recovery_gap * 2, _MIN_RECOVERY_GAP),
                _RECOVERY_REPEAT_WINDOW,
            )
            self._recovery_not_before = now + self._recovery_gap
            self.logger.warning(
                "Agent key recovered again soon after the last recovery: another "
                "copy of this agent (a cloned host with the same credentials) "
                "may be using its key. Waiting before recovering again",
                extra={"wait_seconds": self._recovery_gap},
            )
        else:
            self._recovery_gap = 0.0
        self._last_recovered = now

    async def register_with_server(self) -> bool:
        """Register this agent with the server and save credentials.

        Uses registration key (LUXSWIRL_AUTH_KEY) to register. After approval, agent will
        retrieve its agent-specific key via the recovery endpoint.

        Returns:
            True if registration successful, False otherwise
        """
        auth_key = self.registration_key()
        register_url = server_api.register_url(self.config)

        # Build registration payload
        payload = {
            "hostname": self.hostname,
            "ip_address": configured_address(self.config.get("ip_address")),
            "version": os.getenv("APP_VERSION", "dev"),
            "tags": self.config.get("tags", []),
        }

        headers = {}
        if auth_key:
            headers["Authorization"] = f"Bearer {auth_key}"

        try:
            client = server_client()
            self.logger.info(
                "Registering with server (using registration key)",
                extra={"register_url": register_url},
            )
            with create_client_span("AgentRegistration", "post_registration"):
                response = await client.post(
                    register_url, json=payload, headers=headers, timeout=10.0
                )
            response.raise_for_status()

            data = response_data(response.json())
            agent_id = UUID(data["agent_id"])
            recovery_secret = data.get("recovery_secret")
            status = data.get("status")
            message = data.get("message")

            self.logger.info(
                "Registration successful",
                extra={"server_message": message, "status": status},
            )

            # Save credentials (without agent-specific key yet - will get it
            # after approval) and the recovery secret that key recovery needs.
            # The server has created the agent already, so one it cannot save
            # is used all the same: registering again would create another
            # pending agent for this one install at every try.
            if self.credentials.save(agent_id, recovery_secret=recovery_secret):
                self.logger.info(
                    "Saved agent credentials",
                    extra={"agent_id": str(agent_id)},
                )
            else:
                self.credentials.hold_unsaved_registration(agent_id, recovery_secret)
                self.logger.error(
                    "Failed to save the new agent's credentials: using them, "
                    "and saving them at each heartbeat until the save succeeds",
                    extra={"agent_id": str(agent_id)},
                )
            self.config["agent_id"] = agent_id
            # A new agent and secret: a refusal of the old ones holds
            # nothing back from these.
            self._recovery_refused = False
            self._recovery_not_before = 0.0
            self._last_recovered = None
            self._recovery_gap = 0.0
            return True

        except httpx.HTTPStatusError as e:
            self.logger.exception(
                "Registration failed",
                extra={
                    "status_code": e.response.status_code,
                    "response_text": e.response.text,
                },
            )
            return False
        except EncryptionKeyError:
            # Credentials it cannot save would be lost at restart: stop.
            raise
        # swallowed-exceptions: registration returns failure so the caller retries with backoff
        except Exception:
            self.logger.exception("Registration failed")
            return False

    async def ensure_recoverable(self) -> bool:
        """Re-register credentials that could never be completed.

        Credentials with no agent key yet must recover one after approval, and
        that needs the recovery secret. Without one (saved before it existed)
        the agent registers afresh now, so the operator approves an agent that
        can finish. Credentials that hold their key are left alone.

        Returns:
            False only if a needed re-registration failed
        """
        if self.credentials.api_key or self.credentials.recovery_secret:
            return True
        self.logger.warning(
            "Stored credentials have neither an agent key nor a recovery secret: "
            "registering again; approve the new agent"
        )
        return await self._register_afresh()

    async def register_again_after_revoke(self) -> bool:
        """Answer a heartbeat that refused the recovery secret as well as the key.

        A Revoke voids the secret, so this install can never recover a key.
        The agent asks recover-key once to be sure; refused there by the
        server itself (its marked refusal of the secret) it registers again as
        a new pending agent, for an operator to approve. The old credentials
        are replaced only once the server has taken the new registration: a
        registration that fails (no active registration key) keeps them and
        is tried again after
        `_REGISTER_AGAIN_WAIT`, without asking recover-key again, never at
        every heartbeat. The heartbeat calls this at each beat until it
        returns True or the server accepts a credential again, so the retry
        does not wait for another 401 (past the pending budget the server
        answers 429).

        Returns:
            True if the agent registered again
        """
        if time.monotonic() < self._register_again_not_before:
            return False
        if not self._secret_refused:
            if await self.recover_agent_key():
                return False
            if not self._secret_refused:
                return False
        self.logger.warning(
            "The server refuses this agent's recovery secret (its key was "
            "revoked): registering again; approve the new agent"
        )
        if not await self.register_with_server():
            self._register_again_not_before = time.monotonic() + _REGISTER_AGAIN_WAIT
            return False
        self._secret_refused = False
        # The new agent proves itself with the registration key and its new
        # secret until it is approved and recovers its own key.
        self.config["auth_key"] = self.registration_key()
        return True

    async def register_again_when_forgotten(self) -> bool:
        """Answer the server's word that it has no such agent (its 404 marked
        `agent-unknown`: deleted, or its database reset) by registering
        again, as a new pending agent for an operator to approve.

        The old credentials are replaced only once the server has taken the
        new registration (`register_with_server` saves the new ones in their
        place, or holds them in memory when the disk refuses them); a
        registration that fails (a 429, the server unreachable) keeps them,
        and is tried again at the first marked 404 once the backoff wait
        below has passed. The heartbeat and the checks fetch call this at
        each marked 404, so the retry needs no timer of its own.

        The first is answered at once. A repeat waits: a server that marked
        every 404 would otherwise make the agent register, meet the 404 and
        register again without end. At most one re-registration runs at a
        time, and the next is not before `_REGISTER_AGAIN_WAIT` after the
        last, the wait doubling each time up to `_FORGOTTEN_WAIT_CAP`; one
        `_FORGOTTEN_QUIET` after the last is answered at once again.

        Returns:
            True if the agent registered again
        """
        if self._forgotten_lock.locked():
            self.logger.info("A re-registration after a 404 is already running")
            return False
        async with self._forgotten_lock:
            now = _monotonic()
            last = self._forgotten_last
            if last is not None:
                if now - last >= _FORGOTTEN_QUIET:
                    self._forgotten_wait = _REGISTER_AGAIN_WAIT
                elif now < last + self._forgotten_wait:
                    self.logger.warning(
                        "The server again answers that it has no such agent: "
                        "not registering again yet",
                        extra={
                            "retry_in_seconds": round(last + self._forgotten_wait - now)
                        },
                    )
                    return False
                else:
                    self._forgotten_wait = min(
                        self._forgotten_wait * 2, _FORGOTTEN_WAIT_CAP
                    )
            self._forgotten_last = now
            self.logger.warning(
                "The server has no such agent (deleted, or its database reset): "
                "registering again; approve the new agent",
                extra={"agent_id": str(self.config.get("agent_id"))},
            )
            if not await self.register_with_server():
                self.logger.warning(
                    "Registering again failed: keeping the old credentials, "
                    "and trying again at a later 404"
                )
                return False
            # A new agent: nothing refused of the old one holds it back, and
            # it proves itself with the registration key and its new secret
            # until it is approved and recovers its own key.
            self._secret_refused = False
            self._register_again_not_before = 0.0
            self.config["auth_key"] = self.registration_key()
            return True

    async def _register_afresh(self) -> bool:
        """Drop the stored credentials and register as a new agent."""
        self.credentials.clear()
        self.config.pop("agent_id", None)
        return await self.register_with_server()

    async def recover_agent_key(self) -> bool:
        """
        Recover/retrieve agent-specific API key from server.

        Called after agent approval to get unique agent-specific key.
        Authenticates with the registration key AND this agent's recovery
        secret (header X-Agent-Recovery-Secret). Credentials saved before the
        secret existed cannot recover: the agent registers afresh instead, and
        an operator approves the new registration.

        A 401 the server marks as refusing the recovery secret (a revoke
        voided it) is left to `register_again_after_revoke`.

        Returns:
            True if key retrieved and saved successfully
        """
        if self._recovery_refused or time.monotonic() < self._recovery_not_before:
            return False
        recovery_secret = self.credentials.recovery_secret
        if not recovery_secret:
            self.logger.warning(
                "No recovery secret stored (registered before recovery secrets "
                "existed): registering again; approve the new agent"
            )
            await self._register_afresh()
            return False

        agent_id = self.config.get("agent_id")
        registration_key = self.registration_key()

        if not agent_id:
            self.logger.error("Cannot recover key: no agent_id")
            return False

        if not registration_key:
            self.logger.error("Cannot recover key: no registration key")
            return False

        recovery_url = server_api.recover_key_url(self.config, agent_id)

        headers = {
            "Authorization": f"Bearer {registration_key}",
            "X-Agent-Recovery-Secret": recovery_secret,
        }

        try:
            client = server_client()
            self.logger.info(
                "Recovering agent-specific key",
                extra={"recovery_url": recovery_url},
            )
            with create_client_span("AgentRegistration", "post_recovery"):
                response = await client.post(
                    recovery_url, headers=headers, timeout=10.0
                )
            response.raise_for_status()

            data = response_data(response.json())
            api_key = data.get("api_key")
            message = data.get("message", "")

            if not api_key:
                self.logger.error("Recovery response missing api_key")
                return False

            self.logger.info(
                "Successfully retrieved agent-specific key",
                extra={"server_message": message},
            )

            self._hold_back_repeated_recovery(
                replaced_shown_key=data.get("replaced_shown_key") is True
            )
            # Save agent-specific key to credentials file. The server has
            # already replaced the old key with this one, so it is used even
            # when it cannot be saved: dropping it would only ask again, and
            # replace it again, at every heartbeat.
            if self.credentials.save(agent_id, api_key):
                self.logger.info("Agent-specific key saved and activated")
            else:
                self.credentials.hold_unsaved(api_key)
                self.logger.error(
                    "Failed to save agent-specific key: using it, and saving "
                    "it at each heartbeat until the save succeeds"
                )
            # Update config to use agent-specific key for future requests
            self.config["auth_key"] = api_key
            return True

        except httpx.HTTPStatusError as e:
            status_code = e.response.status_code
            if status_code in (401, 403) and not is_marked_refusal(e.response):
                # Not the server's refusal (a proxy's, a gateway's): temporary,
                # asked again later.
                self._recovery_not_before = time.monotonic() + _DEFAULT_RETRY_AFTER
                self.logger.warning(
                    "Key recovery got a refusal the server did not mark: "
                    "asking again later",
                    extra={"status_code": status_code},
                )
                return False
            if refuses_recovery_secret(e.response):
                self._secret_refused = True
                self.logger.warning(
                    "Key recovery refused: the recovery secret is void",
                    extra={"status_code": status_code},
                )
                return False
            if refuses_registration_key(e.response):
                self._recovery_refused = True
                self.logger.exception(
                    "Key recovery refused: the server does not accept this "
                    "registration key. Set LUXSWIRL_AUTH_KEY to an active "
                    "registration key and restart the agent; it will not ask "
                    "again until then",
                    extra={"status_code": status_code},
                )
                return False
            if status_code == 429:
                self._recovery_not_before = time.monotonic() + _retry_after(e.response)
            self.logger.exception(
                "Key recovery failed",
                extra={
                    "status_code": status_code,
                    "response_text": e.response.text,
                },
            )
            return False
        except EncryptionKeyError:
            # Credentials it cannot save would be lost at restart: stop.
            raise
        # swallowed-exceptions: registration returns failure so the caller retries with backoff
        except Exception:
            self.logger.exception("Key recovery failed")
            return False
