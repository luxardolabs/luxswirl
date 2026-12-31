# Emergency Alerts

Alerts are the server's to send. When LuxSwirl is down, or runs and cannot send them, nobody hears of anything. So an agent can watch LuxSwirl, and tell you itself, by email or a webhook, when it

- has had no answer from LuxSwirl for five minutes, or
- has been told by LuxSwirl for five minutes that it cannot send alerts.

It is a setting of an ordinary agent, off until you give that agent a way to tell you. The agent only connects out, no agent talks to another, and LuxSwirl hands no agent a password.

## Which agent

**One that shares nothing with LuxSwirl's own site:** not its machine, its power or its internet line. An agent beside the server goes down with it. The same holds for where the message goes: a webhook in the house where LuxSwirl runs is cut off by the same power cut, while a mail provider is not.

One agent is enough while it runs. A second one, at a third site, tells you when LuxSwirl and the first are down together. Each tells you by itself, so you then hear of one outage twice.

## Setting it up

Set these where the agent runs. For the agent of `compose.yml`, in `.env`, then `docker compose up -d`. For an agent of its own, in the `environment:` of its compose file ([Agent deployment](../deployment/agent.md)). Give it a mail server, a webhook, or both.

### Email

| Variable                           | What it is                                                                                                                       |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `LUXSWIRL_EMERGENCY_SMTP_HOST`     | The mail server, such as `smtp.example.com`                                                                                      |
| `LUXSWIRL_EMERGENCY_SMTP_PORT`     | Its port. Empty: 587, or 465 with `ssl`, or 25 with `none`                                                                       |
| `LUXSWIRL_EMERGENCY_SMTP_SECURITY` | `starttls`, `ssl` or `none`. Empty: `ssl` on port 465, else `starttls`. `none` only for a mail server on the agent's own network |
| `LUXSWIRL_EMERGENCY_SMTP_USER`     | The login, where the server wants one. Both, or neither                                                                          |
| `LUXSWIRL_EMERGENCY_SMTP_PASSWORD` | Its password. In `.env`, put one with a `$` in single quotes; in a compose file, write each `$` twice                            |
| `LUXSWIRL_EMERGENCY_SMTP_FROM`     | The address it is from: one your mail server lets this login use                                                                 |
| `LUXSWIRL_EMERGENCY_SMTP_TO`       | Who gets it: one address, or several separated by commas                                                                         |

It is plain SMTP, so any provider works.

**Use a login that can only send.** Mail services such as Amazon SES, Mailgun and many hosters give one. An app password of a Gmail account is not one: it can also read the whole mailbox, and it sits on the agent's machine. When Gmail is all there is, use an account made for this alone.

### Webhook

| Variable                            | What it is                                                                     |
| ----------------------------------- | ------------------------------------------------------------------------------ |
| `LUXSWIRL_EMERGENCY_WEBHOOK_URL`    | Where to `POST`. HTTPS, or plain HTTP to an address on the agent's own network |
| `LUXSWIRL_EMERGENCY_WEBHOOK_SECRET` | Optional: a secret to [sign](#checking-the-signature) each message with        |

### For both

| Variable                       | What it is                                                                                                                                                                                                                |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LUXSWIRL_EMERGENCY_CHECKS`    | Optional: name only these checks in a message, by the names they have on this agent, separated by commas. For a name that holds a comma, a JSON list: `["Shop, front"]`. Empty, every failing check of the agent is named |
| `LUXSWIRL_EMERGENCY_TEST_DAYS` | Days between test messages: 7 when empty, 0 for one test alone, when the settings are new                                                                                                                                 |

An agent given settings it cannot use does not start, and its log names the variable. A listed check that the agent does not run is a warning in its log.

## Knowing that it works

The agent sends a **test message** once it has these settings and LuxSwirl answers it, and then every seven days. A test that was not taken is tried again each hour, and at once when you restart the agent: restart it to try a mail server you have just put right.

LuxSwirl shows how that goes: **watches LuxSwirl** on the agent's card on the Agents page, and the agent with its last message on the [Alerting](alerting.md) page, where one that was not sent needs a look, with the reason. A script reads it in `GET /api/v1/admin/alerting` and as `server_watch` of the agent; an assistant with the [MCP](mcp.md) tools `alerting_health` and `get_agent`.

When the weekly test does not come, look there. The agent going offline is told as any agent's is, by an **Agent offline** alert.

## What it tells you

| Message              | When                                                                                                                                                 |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| **The outage**, once | After five minutes: since when, why, and which checks of this agent fail now                                                                         |
| **More checks fail** | While it lasts, for checks that begin to fail: all of them together, and at most every 30 minutes. A check that passed and fails again counts as one |
| **It is over**, once | When LuxSwirl answers again and can send alerts: from when to when, and which checks of this agent still fail                                        |

- **Under five minutes, nobody is told.** The time runs from the first heartbeat that failed, so a restart or an update of the server that takes less says nothing. A message comes five to seven minutes after LuxSwirl went away. A watching agent sends a heartbeat every minute, whatever its interval, and every few seconds after one that failed.
- **No answer** is anything but LuxSwirl taking the heartbeat: no connection, one that hangs, an error, or a proxy's page in its place. LuxSwirl refusing the agent (you disabled or deleted it) is an answer: the agent then watches no longer.
- **It cannot send alerts** by the same rule that holds back the [outside watch](alerting.md#knowing-that-luxswirl-is-down): results are not judged or notifications not sent, the scheduler's passes do not run, the database does not answer, or no alert that is on would tell of an outage through a provider that works. LuxSwirl works that out every half minute, and says nothing of it in the two minutes after it starts.
- **A message that is not taken is tried again** while the outage lasts, first after 30 seconds, then further apart, up to 15 minutes. Once the outage is over, one that was never sent is dropped. The word that it is over goes only to who was told that it began, and is tried for a day.
- **An agent restarted in an outage** does not repeat what it told before. One restarted before it told waits its five minutes again.

### What it does not tell you

- **What other agents see.** It knows its own checks alone. The others keep their results and send them once LuxSwirl is back.
- **That LuxSwirl and this agent are down together.** A second agent does.
- **A snooze, a [maintenance window](maintenance.md) or a [dependency](alerts.md#dependency-suppression).** Those are the server's to know, so a check under one can be named.

### When LuxSwirl is back

The agent sends the results it kept, and the server's own alerts judge them once it has them all:

- **A check that is still down** is told once by the server's alerts, as a new outage, and its recovery when it comes. So you can hear of it twice: from the agent, and from the server.
- **One that failed and recovered meanwhile** is not told by the server. It is in the check's history.
- **One the server had told of before** gets its recovery from the server.

See [Evaluation and de-duplication](alerts.md#evaluation-and-de-duplication).

## What is sent

The email is plain text. The webhook gets a `POST` with a JSON body:

```json
{
  "source": "luxswirl-agent",
  "event": "server_unreachable",
  "subject": "site-two cannot reach LuxSwirl, since 2026-12-31 06:17 UTC",
  "text": "The agent site-two has had no good answer from its LuxSwirl server since 2026-12-31 06:17 UTC. ...",
  "check_name": "LuxSwirl",
  "agent_id": "0197f6a0-5c1e-7c3e-9d55-3f1f0f6f9a10",
  "agent_name": "site-two",
  "status": "error",
  "success": false,
  "is_recovery": false,
  "is_test": false,
  "timestamp": "2026-12-31T06:22:41.512000+00:00",
  "error_message": "no connection to it could be made",
  "since": "2026-12-31T06:17:04.120000+00:00",
  "until": null,
  "failing_count": 1,
  "failing_checks": [
    {
      "check_id": "0197f6a0-7d20-7b11-8f7e-2c9d4b6a1e55",
      "check_name": "Shop front",
      "check_type": "http",
      "target": "shop.example.com",
      "error_message": "Timed out",
      "failing_since": "2026-12-31T06:16:31.004000+00:00",
      "is_new": true
    }
  ],
  "message_id": "5f1c1f0e-8a55-4b0e-9f0e-0c6c2b7f7a11"
}
```

| `event`               | What it says                                                    |
| --------------------- | --------------------------------------------------------------- |
| `server_unreachable`  | The agent gets no answer                                        |
| `server_cannot_alert` | LuxSwirl answers, and says why it cannot send alerts            |
| `more_checks_failing` | `is_new` marks the checks that began to fail since the last one |
| `server_back`         | It is over, `until` when; `is_recovery` and `success` are true  |
| `test`                | A test; `is_test` and `success` are true                        |

`failing_checks` holds 50 at most, and `failing_count` how many there are. A message tried again has the same `message_id`, and an email the same `Message-ID`. Any 2xx answer is a yes, and a redirect is not followed.

Nobody knows who reads a message, so it holds no more than a viewer of LuxSwirl is shown. `target` is the host alone. The error is what kind of failure it was (`Connection refused`, `Unexpected HTTP status`), never the text itself, which can quote what the target answered. A synthetic check's says only the type of what failed (`Synthetic check failed: TimeoutError`).

### Checking the signature

With a secret set, each `POST` has the header `X-LuxSwirl-Signature: t=<unix seconds>,v1=<hex>`. `v1` is the HMAC-SHA256, under the secret, of the time, a full stop and the body exactly as received:

```python
import hashlib, hmac, time

def is_ours(header: str, body: bytes, secret: str) -> bool:
    at, _, sent = header.removeprefix("t=").partition(",v1=")
    made = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(made, sent) and abs(time.time() - int(at)) < 300
```

## Who can read the password and the address

The agent takes the login, the webhook's address and its secret out of its environment as it starts, so no browser or other process it starts is given them. They are in none of its reports, and are hidden in its log. It connects to the mail server over verified TLS, or not at all, and never to a cloud metadata address. What it keeps on its disk of what it told holds none of them.

They are in the container's configuration, as the registration key is: whoever can run `docker inspect` on that machine reads them. A [synthetic check's script](checks.md#8-synthetic-playwright) is given none, and the ways to open a file are refused in one; but it is an administrator's code in the agent's own container, so one set on reading that configuration could ([SECURITY.md](../../SECURITY.md)). That is one more reason for a login that can only send, and for a webhook that posts to one place alone.
