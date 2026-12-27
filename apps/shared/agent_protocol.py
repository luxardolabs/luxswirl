"""Names the agent and the server agree on in the agent protocol.

Every refusal the server sends an agent, every 401 and 403 on every route of
the agent protocol, carries the refusal header. The agent believes only a
marked refusal: a 401 or 403 without it comes from something in between (a
proxy, a gateway, a misrouted service, a server from before the mark) and is
retried like any other temporary failure, never read as the server's word on
the agent's credentials. So an agent needs a server that marks its refusals.

The value names what was refused, where the agent acts on it:

- `recovery-secret`: the agent's recovery secret (a revoke voids it): the
  agent registers again.
- `agent-key`: a heartbeat's key, sent without the secret, in the agent-key
  format or from an agent not pending or rejected (a revoke clears the key):
  the agent proves its recovery secret next, to recover a new key or learn
  that a revoke voided it.
- `registration-key`: the shared registration key (register, recover-key, a
  heartbeat in any other format from a pending or rejected agent with no key):
  the agent needs a new LUXSWIRL_AUTH_KEY.

- `refused`: any other refusal (an agent that is not active, a job or check
  that is not its own, the same-origin guard's 403 to a cross-site request).

The server marks one 404 the same way: `agent-unknown`, on any agent route,
when it has no row for the agent the request names (an operator deleted it,
or the database was reset). The agent registers again only on that mark,
never on a 404 without it (a proxy's page, a wrong route, a server from before
the mark), which it retries as a temporary failure, credentials kept.

An agent says what it can do that not every agent can: `AGENT_FEATURES`, sent as
`features` with each heartbeat and each fetch of its checks. The server hands a
check that needs a feature only to an agent that names it. An agent that names
none has none.
"""

from typing import Any

REFUSAL_HEADER = "X-LuxSwirl-Refused"
RECOVERY_SECRET_REFUSED = "recovery-secret"
AGENT_KEY_REFUSED = "agent-key"
REGISTRATION_KEY_REFUSED = "registration-key"
REFUSED = "refused"
AGENT_UNKNOWN = "agent-unknown"

# The statuses that are refusals, and so always carry the header.
REFUSAL_STATUSES = frozenset({401, 403})
# The status the server answers, marked AGENT_UNKNOWN, for an agent it has no
# row for.
AGENT_UNKNOWN_STATUS = 404

# Judges an HTTP answer by `accepted_statuses` (app.shared.accepted_status).
FEATURE_ACCEPTED_STATUSES = "accepted-statuses"
# Judges what an answer holds by `assertions` (app.shared.check_assertion).
FEATURE_ASSERTIONS = "assertions"
# Runs a check once when someone asks, and answers its result (check runs).
FEATURE_CHECK_RUNS = "check-runs"
# Finishes a TLS handshake on a tcp check, and reports the certificate (`tls`).
FEATURE_TCP_TLS = "tcp-tls"
# Puts a stored secret in place of a reference to it (app.shared.secret_reference). An
# agent names it only when what the server sends it is not read on the way
# (app.agent.features).
FEATURE_SECRETS = "secrets"
# Sends a check's `headers` and `body`, and dials its `connect_to`
# (app.shared.request_settings).
FEATURE_REQUEST = "request-settings"
# Hands a synthetic script its check's target and parameters
# (app.shared.script_params).
FEATURE_SCRIPT_PARAMS = "script-params"
# Fails a run slower than the check's `latency_fail_ms`.
FEATURE_LATENCY_LIMIT = "latency-limit"
# What an agent of this release can do.
AGENT_FEATURES = (
    FEATURE_ACCEPTED_STATUSES,
    FEATURE_ASSERTIONS,
    FEATURE_CHECK_RUNS,
    FEATURE_TCP_TLS,
    FEATURE_SECRETS,
    FEATURE_REQUEST,
    FEATURE_SCRIPT_PARAMS,
    FEATURE_LATENCY_LIMIT,
)


def response_data(body: object) -> dict[str, Any]:
    """The payload of a successful answer: every success body of the API is the
    envelope `{"data": <payload>}`; an error body is `{"error": ..., ...}`.

    Raises:
        ValueError: If `body` is not the envelope around an object.
    """
    if isinstance(body, dict):
        data = body.get("data")
        if isinstance(data, dict):
            return data
    raise ValueError('not the API\'s success envelope ({"data": {...}})')
