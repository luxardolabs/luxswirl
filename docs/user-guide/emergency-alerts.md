# Emergency Alerts

Alerts are the server's to send. While an agent cannot reach its server, that agent can tell a webhook of its own that a check you named has failed, so an outage during the server's own is not found out hours later.

It is off until the agent's environment names a webhook, and it is set per agent, where the agent runs. Nothing about it is stored on the server.

## Setting it up

| Variable                            | Required | What it is                                                                                                                                                                  |
| ----------------------------------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LUXSWIRL_EMERGENCY_WEBHOOK_URL`    | Yes      | Where to `POST`. HTTPS, or plain HTTP to an address on your own network                                                                                                     |
| `LUXSWIRL_EMERGENCY_CHECKS`         | Yes      | The checks to tell of, by the names they have on this agent, separated by commas: `Shop front, Payments API`. For a name that holds a comma, a JSON list: `["Shop, front"]` |
| `LUXSWIRL_EMERGENCY_WEBHOOK_SECRET` | No       | A secret to [sign](#checking-the-signature) each message with                                                                                                               |

For the agent of `compose.yml`, put them in `.env` and run `docker compose up -d`. For an agent of its own, add them to the `environment:` of its compose file ([Agent deployment](../deployment/agent.md)).

An agent given settings it cannot use does not start, and its log names the variable. A listed name that none of its checks has is a warning in its log: look for it after you set this up, since a check renamed on the server has to be renamed here too.

Choose a webhook that does not need the server's network: if both are behind the same line, one cut takes both.

## When it is sent

- **The server cannot be reached.** Every attempt to send a report failed (three, two seconds apart, so about six seconds in all, or longer where each has to time out), and at the last one no connection could be made, or a proxy in front of the server answered `502`, `503` or `504` in its place. When LuxSwirl itself answered any of them, whatever it answered (a `401`, a `429`, its own `503` while it is busy), it can be reached, and nothing is sent.
- **And a listed check's newest result is a failure.** Its retries have been used up, as for any result.

A check is told of at most once every 15 minutes while both last. When it passes again, one more message says so, whether or not the server is back by then. A message the webhook refuses, or that cannot be delivered, is tried again with the check's next result at least a minute later.

**Behind a proxy,** a stopped server is noticed as well: the front that `setup.sh` installs answers `502` for it, and so do most proxies. The first message can take about a minute, since that front waits for a server that has just stopped before it says so. The agent tells such an answer from LuxSwirl's own by its body, so a proxy that replaces LuxSwirl's error pages with its own makes a busy server look like one that is down. A proxy that keeps the agent waiting for more than 30 seconds and answers nothing says neither, and nothing is sent.

**A restart or an upgrade of the server** is an outage like any other to the agent, behind a proxy or not. One over before a report has used up its attempts sends nothing. A longer one, as an upgrade is and a plain restart can be, sends a message for each listed check that is failing just then, and one more when that check passes again; while every listed check passes, it sends nothing.

What the agent does not know: a [snooze or a maintenance window](maintenance.md), what a check [depends on](alerts.md#dependency-suppression), and how many failures in a row an alert waits for are all the server's. Each agent of a check that several run sends its own. An agent restarted in between has forgotten what it told.

## When the server is back

The agent sends the results it kept, and the server's own alerts judge them once it has them all:

- **A check that is still down** is told once by the server's alerts, as a new outage, and its recovery when it comes. So you hear of that outage twice: from the agent, and from the server.
- **One that failed and recovered while the server was away** is not told by the server at all, neither its start nor its end. It is in the check's history. The agent's two messages are all you get of it.
- **One the server had told of before the cut** gets its recovery from the server.

So the server's return brings at most one notification a check for each alert, however long it was away. See [Evaluation and de-duplication](alerts.md#evaluation-and-de-duplication).

To know that the server itself is down, with nothing else failing, have [something outside watch it](alerting.md#knowing-that-luxswirl-is-down).

## What is sent

A `POST` with a JSON body. The fields the server's own [webhook notifications](notifications.md) have too are named and written the same way:

```json
{
  "source": "luxswirl-agent",
  "text": "Shop front is DOWN since 2026-12-28 02:15 UTC, seen by the agent site-two: Timed out. The LuxSwirl server cannot be reached from there",
  "check_id": "0197f6a0-7d20-7b11-8f7e-2c9d4b6a1e55",
  "check_name": "Shop front",
  "check_type": "http",
  "target": "shop.example.com",
  "agent_id": "0197f6a0-5c1e-7c3e-9d55-3f1f0f6f9a10",
  "agent_name": "site-two",
  "status": "error",
  "success": false,
  "is_recovery": false,
  "latency_ms": null,
  "timestamp": "2026-12-28T02:17:04.512000+00:00",
  "error_message": "Timed out",
  "failing_since": "2026-12-28T02:15:04.120000+00:00",
  "server_unreachable_since": "2026-12-28T02:15:31.004000+00:00"
}
```

`failing_since` is the first failure in a row that this agent saw since it started, and null once the check passes.

`check_id` tells two checks of one name apart: an agent can run one of its own and another agent's that replicates to it, and each is told of by itself.

Nobody knows who reads the webhook, so it is sent no more than a viewer of the server is shown. `target` is the host alone. The error is what kind of failure it was (`Connection refused`, `Unexpected HTTP status`, `Response did not match what the check expects`), never the text itself, which can quote what the target answered: that text is on the server, once the agent has reported it. A synthetic check's says only the type of what failed (`Synthetic check failed: TimeoutError`). Any 2xx answer is a yes, and a redirect is not followed.

### Checking the signature

With a secret set, each message has the header `X-LuxSwirl-Signature: t=<unix seconds>,v1=<hex>`. `v1` is the HMAC-SHA256, under the secret, of the time, a full stop and the body exactly as received:

```python
import hashlib, hmac, time

def is_ours(header: str, body: bytes, secret: str) -> bool:
    at, _, sent = header.removeprefix("t=").partition(",v1=")
    made = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(made, sent) and abs(time.time() - int(at)) < 300
```

## Who can read the address and the secret

The agent takes both out of its environment as it starts, so no browser or other process it starts is given them. They are in none of its reports, and are hidden in its log. They are in the container's configuration, as the registration key is: whoever can run `docker inspect` on that machine reads them. A [synthetic check's script](checks.md#8-synthetic-playwright) is given neither, and the ways to open a file are refused in one; but it is an administrator's code in the agent's own container, so one set on reading that configuration could ([SECURITY.md](../../SECURITY.md)). Use a webhook of its own for this, which can post to one place alone.
