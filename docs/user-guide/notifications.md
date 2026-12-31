# Notifications

The notification system has two parts:

- **Notification providers** — the destinations notifications are sent to (Email, Webhook, Home Assistant). Configured once and attached to alerts.
- **Notification logs** — a complete audit trail of every notification an alert decided, and how its delivery went.

Decision and delivery are asynchronous. An agent's report only stores its results; an alert decision worker in the server then decides each check's new results, oldest first, and records one notification per attached provider as **Pending**. A delivery worker sends each one, separately from the agent's report and from every other provider, and records the outcome on the same log row. An agent's report is never held up by an alert decision or a slow provider, and if one provider fails, the others still receive theirs. Each server process's delivery worker has 20 delivery slots, handed out in turn across providers, the provider with the fewest deliveries in flight first; no provider has more than 10 deliveries in flight, counted across every server process; and a provider with nothing in flight starts its first delivery at once, even when every slot is held, so providers that never answer, however many, never hold up one that does. A server that stops hands back the deliveries it cut off, to be sent again at once. So providers that never answer, however many, delay nobody else's notifications. Notifications about one check (or agent) from one alert reach each provider in the order they were decided: a recovery is never delivered before its outage. A delivery that fails in a way that may pass (a timeout, a connection error, an HTTP 5xx, 408 or 429) is tried again, up to 5 attempts, after 30 seconds, 2, 10 and 30 minutes; one that would fail the same way again (an HTTP 4xx, a blocked address, a header HTTP cannot send, a setting that cannot be read or holds no address) fails at once, and so does an email whose server refused some of its recipients, since the others already have it. An attempt is cut off after 120 seconds. A server that stops mid-delivery leaves the notification **Sending**; it is delivered again once its 3-minute claim lapses, so a notification can, rarely, arrive twice.

**Access:** providers under **Settings → Notifications**; logs via **Notifications** in the sidebar (`/notification-logs`).

| Provider                | Sends                                   | Typical use                                    |
| ----------------------- | --------------------------------------- | ---------------------------------------------- |
| **Email (SMTP)**        | Email (HTML with a plain-text fallback) | Engineering teams, on-call, stakeholders       |
| **Webhook (HTTP POST)** | JSON or form POST to any URL            | Custom systems, automation tools, a relay      |
| **Home Assistant**      | Webhook shaped for HA automations       | HA dashboards, mobile push, smart-home actions |

**How settings are read.** Each field is held to its type when a provider is saved, over the web, the API or MCP: a yes/no field takes `true`, `on`, `yes`, `1`, `false`, `off`, `no` or `0`, a number stays in its field's range, a number sent for a text field (a password of digits) is kept as text, a subject is one line, and an address field holds email addresses separated by commas. A field left blank takes its default. A value that does not fit is refused with the field's name, never the value. A provider saved before these rules still sends: a number out of range is brought into it, and an optional field that cannot be read takes its default (**Verify SSL** on, **Ignore TLS Error** off), with a warning in the server's log; an address list keeps the addresses in it, a **From Email** the address found in it however it was written, and one that holds none fails each delivery with the field's name.

______________________________________________________________________

## Email (SMTP)

Sends notifications via an SMTP server.

| Field                 | Required | Default  | Notes                                                                                                                               |
| --------------------- | -------- | -------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| **Hostname**          | Yes      | —        | SMTP server, e.g. `smtp.gmail.com`, `smtp.office365.com`, or `localhost`. Held to Network Protection, as a Post URL is              |
| **Port**              | Yes      | 587      | 25 (none), 587 (STARTTLS), 465 (SSL/TLS)                                                                                            |
| **Security**          | Yes      | STARTTLS | `None` (no encryption — not for external SMTP), `STARTTLS` (upgrade to TLS), `SSL/TLS` (TLS from the start)                         |
| **From Email**        | Yes      | —        | Sender address, one: `Alerts <alerts@example.com>`, or `alerts@example.com` alone, which is sent as `LuxSwirl <alerts@example.com>` |
| **To Email**          | Yes      | —        | Recipient addresses, separated by commas; a name with a comma in it is quoted: `"Smith, John" <j@x.com>`                            |
| **Username**          | No       | —        | SMTP auth user (usually the email). Leave blank if the server needs no auth                                                         |
| **Password**          | No       | —        | SMTP auth password. For Gmail use an **app password**, not your account password                                                    |
| **CC** / **BCC**      | No       | —        | Additional / hidden recipients, written as **To Email** is                                                                          |
| **Ignore TLS Error**  | No       | false    | Skips TLS cert validation — testing with self-signed certs only                                                                     |
| **Custom Subject**    | No       | —        | Overrides the default subject; sent as written, its variables filled in                                                             |
| **Timeout (seconds)** | No       | 30       | Range 1–300                                                                                                                         |

A mail server that refuses some of the recipients and takes the message for the others makes the notification **Failed**, with how many were refused and the server's code (`1 of 2 recipients refused (SMTP 550)`). It is not sent again: the others have it, so its alert counts as told, and it counts towards the rate limit. A line break in the text put into a subject, an error's say, becomes a space.

Whether an email counts as received is what the server said of the message: one it refused (a 4xx or 5xx answer) reached nobody, whatever the server does afterwards, and one it was sent whole and never answered, or answered with something that is no SMTP reply, may have been. Every attempt at one notification carries the same `Message-ID`, so a mail server or reader that drops duplicates shows a repeated one once.

Emails are sent as **HTML with a plain-text fallback**. Both open with the subject's emoji and word, and the check's status has its own. The HTML version has them in a header of the news's color (green, red, amber or gray), an organized field layout, monospace technical details, and a mobile-responsive design.

**Default subject:** an emoji, a word, the check's name and, where there is one, the reason. The word says what the alert found, so a slow answer or a certificate about to expire is never called UP, though the check itself succeeded.

| The alert found                                                                 | Subject                                                     |
| ------------------------------------------------------------------------------- | ----------------------------------------------------------- |
| The check failed, or a Latency Threshold alert has news while the check is down | `🔴 DOWN: Production API - Connection timeout`              |
| The check succeeds again                                                        | `✅ UP: Production API`                                     |
| Latency over its limit (`>`, `>=`)                                              | `⚠️ SLOW: Production API - 2,300 ms`                        |
| Latency that meets a `<`, `<=` or `==` threshold                                | `⚠️ LATENCY: Production API - 3 ms`                         |
| Latency back on the acceptable side                                             | `✅ LATENCY OK: Production API - 120 ms`                    |
| A certificate near its expiry                                                   | `⚠️ CERTIFICATE: Production API - expires in 5 days`        |
| A certificate already expired                                                   | `⚠️ CERTIFICATE: Production API - expired 3 days ago`       |
| A certificate whose expiry cannot be read                                       | `⚠️ CERTIFICATE: Production API - expiry could not be read` |
| A renewed certificate                                                           | `✅ CERTIFICATE OK: Production API - expires in 90 days`    |
| A check that stopped reporting                                                  | `⚪ NO DATA: Production API`                                |
| A silent check that reports again, whatever its result                          | `✅ REPORTING: Production API`                              |
| An agent offline                                                                | `🔌 OFFLINE: prod-agent-01`                                 |
| An agent back online                                                            | `✅ ONLINE: prod-agent-01`                                  |

A repeat of an alert that goes on has the same form, with the figures of the result it tells of. When another recent result shows the check down, the subject says DOWN with no reason. While one agent sees a renewed certificate and another agent of the same check does not yet, nothing is sent: `✅ CERTIFICATE OK` comes once every one of them does. A test send has `[TEST]` in front. The reason is one line of at most 80 characters: each web address in it is cut to its host, credentials are masked, and a synthetic check's failure is named by its type alone. The check's address and the whole error are in the message.

**Default message template:**

```
Check: {{NAME}}
Type: {{TYPE}}
Target: {{HOSTNAME_OR_URL}}
Status: {{STATUS}}
Latency: {{LATENCY}}
Agent: {{AGENT}}
Timestamp: {{TIMESTAMP}}
Error: {{ERROR_MESSAGE}}
Detail: {{DETAIL}}
```

In this default message, the status of a silent check that reports again is `REPORTING`, and of an agent that is back `ONLINE`.

**Gmail example** (create an [app password](https://myaccount.google.com/apppasswords) first):

```
Hostname: smtp.gmail.com      Username: your-email@gmail.com
Port:     587                 Password: <app-specific password>
Security: STARTTLS            From Email: your-email@gmail.com
                              To Email:   recipient@example.com
```

**Office 365 example:**

```
Hostname: smtp.office365.com  Username: your-email@company.com
Port:     587                 Password: <your password>
Security: STARTTLS            From Email: your-email@company.com
                              To Email:   team@company.com
```

______________________________________________________________________

## Webhook (HTTP POST)

Sends an HTTP POST with the full check/alert context — for a custom endpoint, an automation tool, or a relay to a chat or paging service.

| Field                   | Required | Default | Notes                                                                         |
| ----------------------- | -------- | ------- | ----------------------------------------------------------------------------- |
| **Post URL**            | Yes      | —       | `http://` or `https://` and a host; held to Network Protection (below)        |
| **Request Body Preset** | No       | `json`  | `json` (`application/json`) or `form` (`application/x-www-form-urlencoded`)   |
| **Additional Headers**  | No       | —       | JSON object of header key/values, e.g. `{"Authorization": "Bearer token123"}` |
| **Timeout (seconds)**   | No       | 10      | Range 1–60                                                                    |
| **Verify SSL**          | No       | true    | Set false only for testing with self-signed certs                             |

The Post URL is held to Settings > Security > Network Protection when the provider is saved and on every send: a cloud-metadata address is always refused, and a private one (a LAN host, `localhost`) is refused when **Block Private Network Targets** is on. Each send connects to the address its own lookup allowed, never one a later lookup returns, and never through a proxy set in the server's environment. A refused send is logged and stored as `CheckTargetBlockedError` with the address and range.

The endpoint's answer is its HTTP status alone: a 2xx is a delivery, and the body is not read. A request sent whole that gets no status in time may have been received, and counts as such; any other status, a dropped connection or an answer that is not HTTP does not. The same holds for Home Assistant.

Each header name must be an HTTP token (letters, digits and `` !#$%&'*+-.^_`|~ ``), and each value text of printable ASCII, spaces and tabs, with no space at either end. A value holding a line break (CR or LF), another control character or a non-ASCII character is refused when the provider is saved, as a 422 naming the header, never its value (a NUL is refused anywhere in a config); a token pasted with a trailing newline is the usual cause. `Content-Length` and `Transfer-Encoding` are refused, since the request sets them itself (in a provider saved before that, they are left out). A header set in any letter case replaces LuxSwirl's own of that name (`Content-Type`, `User-Agent`). A stored provider whose header cannot be sent fails each delivery and test before any connection is made, its logged error naming the header.

**Payload (JSON preset):**

```json
{
  "check_name": "Production API",
  "check_type": "http",
  "target": "https://api.example.com/health",
  "agent_id": "abc-123-def",
  "agent_name": "prod-agent-01",
  "status": "error",
  "success": false,
  "previous_status": "success",
  "latency_ms": 2345.67,
  "timestamp": "2024-01-15T14:32:01Z",
  "error_message": "Connection timeout after 30 seconds",
  "error_type": "timeout_error",
  "detail": null,
  "job_output": null,
  "http_status_code": null,
  "alert_name": "API Down",
  "alert_description": "Alerts when production API fails",
  "is_recovery": false,
  "consecutive_failures": 3,
  "is_test": false
}
```

`error_type` is one of six broad categories (`timeout_error`, `connection_error`, `database_error`, `query_error`, `authentication_error`, `unknown_error`), so show `error_message`, which says what happened. `detail` is what the alert found when its news is not the check's status (an SSL Certificate Expiry alert: "SSL certificate expires in 5 days"), else null. `job_output` is the end of what a [heartbeat](heartbeats.md#say-why-it-failed)'s job sent as it failed, in its own words, else null: show it as text. `status` is `success`, `error`, `no_data` (a No Data alert: the check stopped reporting) or `offline` (an Agent Offline alert, whose `check_name` is `Agent <name>` and `check_type` is `agent`). `is_test` is true on a test send alone, so an automation that acts on an outage can leave tests out.

**Slack, Discord and PagerDuty do not take this payload.** Each accepts only its own message shape, so a webhook pointed straight at one fails on every send, usually with an HTTP 400. Two ways that work:

- **A relay.** Point the Post URL at something that takes any JSON and posts it on in the service's shape: an automation tool (n8n, Zapier, Make, Node-RED) or a small service of your own. For example, from the payload above:

| Service             | What the relay posts                                                                                                                                                                       |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Slack webhook       | `{"text": "Production API is error: Connection timeout after 30 seconds"}`                                                                                                                 |
| Discord webhook     | `{"content": "Production API is error: Connection timeout after 30 seconds"}`                                                                                                              |
| PagerDuty Events v2 | `{"routing_key": "<key>", "event_action": "trigger", "dedup_key": "Production API", "payload": {"summary": "Production API is error", "source": "prod-agent-01", "severity": "critical"}}` |

- **Email.** Use an **Email** provider with the address the service gives you: a Slack channel's email address, or a PagerDuty service's email integration.

______________________________________________________________________

## Home Assistant

Sends a webhook to Home Assistant for use in automations, dashboards, and the companion app. Same fields as Webhook, but the **Post URL** must contain `/api/webhook/` (e.g. `https://your-ha.com/api/webhook/luxswirl_monitor`).

**Payload** (nested for easy use in automations):

```json
{
  "event_type": "luxswirl_monitor_alert",
  "name": "Production API",
  "status": "down",
  "msg": "Production API is DOWN: Connection timeout after 30 seconds",
  "data": {
    "check":   { "name": "Production API", "type": "http", "target": "https://api.example.com/health" },
    "agent":   { "id": "abc-123-def", "name": "prod-agent-01" },
    "status":  { "current": "error", "previous": "success", "success": false, "is_recovery": false },
    "performance": { "latency_ms": 2345.67, "http_status_code": null },
    "error":   { "message": "Connection timeout after 30 seconds", "type": "timeout_error" },
    "job_output": null,
    "alert":   { "name": "API Down", "description": "Alerts when production API fails", "detail": null, "consecutive_failures": 3 },
    "timestamp": "2024-01-15T14:32:01Z",
    "is_test": false
  }
}
```

`name`, `status` (`up` or `down`) and `msg` are the short form, for an automation that reads top-level fields; `data` has the whole of it. `error` is null when there is no error message (a recovery), and `alert.detail` and `job_output` are the webhook payload's.

`data.status.current` is one of the webhook payload's four words, never `up` or `down`. **Test** posts a check named `Test Check` of type `test`, with `success` true and no agent id; a test sent over the API or MCP can carry a real check's latest result instead. Either has `data.is_test` true and a `msg` that starts `TEST: `, and nothing in the notification log.

**Automation example:** a push for each alert, and a notification in Home Assistant that clears itself when the check recovers. Paste it into `automations.yaml`, or into the editor's YAML mode without the leading `- `.

```yaml
- alias: LuxSwirl alert
  mode: queued          # one push after another; "single" drops all but the first of a burst
  max: 50               # how many can wait (Home Assistant's default is 10)
  triggers:
    - trigger: webhook
      webhook_id: luxswirl-CHANGE-ME-long-random-text
      allowed_methods: [POST]
      local_only: true  # false only when LuxSwirl reaches Home Assistant from outside its network
  variables:
    d: "{{ trigger.json.data }}"
    state: >-
      {% if d.is_test %}🧪 TEST
      {% elif d.status.is_recovery %}🟩 UP
      {% elif d.status.success %}ℹ️ NOTE
      {% else %}🟥 {{ {'no_data': 'NO DATA', 'offline': 'OFFLINE'}.get(d.status.current, 'DOWN') }}
      {% endif %}
    news: >-
      {{ [d.alert.detail or '', d.error.message if d.error else '', d.check.target,
          'via ' ~ d.agent.name if d.agent.name else ''] | select | join(' — ') }}
  actions:
    - action: notify.mobile_app_YOUR_PHONE
      data:
        title: "{{ state }}: {{ d.check.name }}"
        message: "{{ news }}"
    - choose:
        - conditions: "{{ d.status.is_recovery }}"
          sequence:
            - action: persistent_notification.dismiss
              data:
                notification_id: "luxswirl_{{ d.check.name | slugify }}"
        - conditions: "{{ not d.status.success and not d.is_test }}"
          sequence:
            - action: persistent_notification.create
              data:
                title: "{{ state }}: {{ d.check.name }}"
                message: "{{ news }}"
                notification_id: "luxswirl_{{ d.check.name | slugify }}"
```

NOTE is news that is no outage: a certificate near its expiry. The Post URL is `https://your-ha.com:8123/api/webhook/` and the `webhook_id`. That id is the only secret: anyone who has it can post here, so make it long and random.

______________________________________________________________________

## Managing providers

**Create:** Settings → Notifications → **Add Notification Provider** → pick a type → fill in the fields, plus:

- **Friendly Name** — display name used throughout the UI (e.g. "On-Call Email", "Chat relay").
- **Ticked on new alerts** (default off) — its box is ticked on the form of each new alert. Alerts already made are not changed.
- **Is Enabled** (default true) — a disabled provider sends nothing.

Then **Create Provider** and **Test** it to verify the configuration.

**Edit:** changes apply to every alert using the provider.

**Delete:** removes the provider configuration and its alert mappings. Notification logs and the alerts themselves are **not** deleted (the alerts just lose this provider).

**Enable/disable:** the toggle on each provider card suppresses or resumes sending without losing configuration — handy during maintenance or while testing.

______________________________________________________________________

## Templates and variables

Subjects and messages support `{{VARIABLE}}` substitution:

| Variable              | Value                                 |     | Variable          | Value                                                     |
| --------------------- | ------------------------------------- | --- | ----------------- | --------------------------------------------------------- |
| `{{NAME}}`            | Check display name                    |     | `{{AGENT}}`       | The agent's name                                          |
| `{{HOSTNAME_OR_URL}}` | Check target                          |     | `{{TIMESTAMP}}`   | Execution time                                            |
| `{{STATUS}}`          | "UP" / "DOWN" / "NO DATA" / "OFFLINE" |     | `{{TYPE}}`        | Check type                                                |
| `{{LATENCY}}`         | Response time                         |     | `{{ALERT}}`       | Alert name                                                |
| `{{ERROR_MESSAGE}}`   | Error details                         |     | `{{HTTP_STATUS}}` | HTTP status code                                          |
| `{{DETAIL}}`          | What the alert found (SSL expiry)     |     | `{{EMOJI}}`       | The emoji of the default subject for what the alert found |

**Substitution rules:** variables are **case-sensitive** (`{{NAME}}`, not `{{name}}`); a null/missing value renders as `N/A` / `No error` / `Unknown` as appropriate; everything is coerced to string; a value that itself looks like a variable is left as text; values are **not** HTML-escaped.

`{{STATUS}}` is the check's own status, so it is "UP" in a warning about a slow answer or a certificate of a check that succeeds, and in the end of a silence; `{{EMOJI}}` goes by what the alert found.

**Precedence (most specific wins):** alert custom template → provider custom template → built-in default.

```
Default:  🔴 DOWN: Production API - Connection timeout
Provider: Alert: {{ALERT}} - {{NAME}} is {{STATUS}}
Alert:    [CRITICAL] {{NAME}} DOWN
Result for that alert → [CRITICAL] Production API DOWN
```

**Subject examples:**

```
{{ALERT}}: {{NAME}} is {{STATUS}}        → Critical Services Down: Production API is DOWN
{{NAME}} {{STATUS}} ({{LATENCY}})         → Production API DOWN (2345.67ms)
{{EMOJI}} {{NAME}}: {{ALERT}}             → 🔴 Production API: Critical Services Down
[{{TIMESTAMP}}] {{NAME}} {{STATUS}}       → [2024-01-15T14:32:01Z] Production API DOWN
```

**Message examples:**

```
# Detailed
Service: {{NAME}}
URL: {{HOSTNAME_OR_URL}}
Current Status: {{STATUS}}
Response Time: {{LATENCY}}
Monitored By: {{AGENT}}
Check Time: {{TIMESTAMP}}
Error Details: {{ERROR_MESSAGE}}

# Concise
{{NAME}} is {{STATUS}}
{{ERROR_MESSAGE}}
Time: {{TIMESTAMP}}

# With a runbook link
Alert: {{ALERT}}
Check: {{NAME}} ({{TYPE}})
Status: {{STATUS}}
Latency: {{LATENCY}}
Error: {{ERROR_MESSAGE}}

Runbook: https://wiki.example.com/runbooks/{{NAME}}
```

______________________________________________________________________

## Notification logs

The logs page summarizes **Total / Sent Successfully / Awaiting Delivery / Failed** and lists every notification. Each row shows timestamp, alert, provider, check type, check name, target, check result (Up/Down), latency, notification status, any error, and actions (view check, snooze/un-snooze). Filter by **Status**, **Alert**, **Provider**, and **Per Page**; filters persist in the URL for sharing.

| Status           | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Pending**      | Decided, waiting for the delivery worker (usually a second or two)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| **Sending**      | Being delivered now                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| **Retrying**     | An attempt failed in a way that may pass; tried again later (see above). The Error column has the last attempt's error                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| **Sent**         | Delivered — provider returned success (2xx / SMTP OK)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| **Failed**       | Delivery failed for good (a refusal that would repeat, or the last attempt); the Error column has the message. Common causes: bad config, network, auth failure, timeout, invalid recipient. The outage is sent to that provider again within the hour while it lasts (see [Alerts](alerts.md#evaluation-and-de-duplication))                                                                                                                                                                                                                                                                                                                                                                                                       |
| **Rate Limited** | Suppressed by the provider's rate limit (see below) An outage no provider was sent is announced once the window has room, if it still goes on                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| **Deduplicated** | Suppressed by alert de-duplication (same status within the resend window)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| **Suppressed**   | Not delivered for an audited reason in the Error column — **"Notification provider is disabled"** (re-enable it); a change made after the notification was decided: **"Notification provider is deleted"**, **"Alert is disabled"**, **"Notification provider is not on the alert"** (removed from it, or its link disabled), **"Check is not on the alert"**, **"Check is deleted"** or **"Alert is snoozed for the check"**; **"Recovered; recovery not announced"** (the end of an outage nobody was told of, or of an alert that does not notify on recovery); or **"Suppressed: parent check '\<name>' is down"** (cascade suppression — resumes automatically when the parent recovers; see [Checks → Depends On](checks.md)) |

**Snooze** pauses notifications for one **alert–check relationship**. From a log row, click **Snooze** (adds 15 minutes; click again to extend; the button shows remaining time like `1h 30m`); **un-snooze** to resume immediately. Snooze is scoped to that pair only — the same alert on other checks, and other alerts on the same check, keep notifying. Monitoring and data collection continue while snoozed.

```
Alert "API Down" on check "Production API", snoozed 15m:
  • "API Down" for "Production API"  → snoozed
  • "API Down" for other checks      → still notify
  • other alerts for "Production API"→ still notify
```

The **view check** action opens that check's detail panel (30-minute status bar, latency chart, stats) without leaving the page.

______________________________________________________________________

## Rate limiting

Each provider can cap its own volume to prevent spam, on its form or over the API:

| Field                           | Default | Notes                                                             |
| ------------------------------- | ------- | ----------------------------------------------------------------- |
| **Rate Limit Count**            | none    | Max notifications per window. Blank (`null`) = unlimited          |
| **Rate Limit Window (minutes)** | 60      | The counting window, up to 525600 (a year); required with a count |

When the delivery worker is about to send a notification, it counts how many were sent via that provider within the window, by when they were delivered (a failed one that somebody received, or may have, included), plus every other one being sent now (a notification left **Sending** by a server that stopped, whose claim has lapsed, is not counted, and a notification never counts against itself). One the limit held back was not sent and does not count, so a provider asked for more than its limit keeps sending up to it. If the count has reached the limit, it does not send and logs it as `rate_limited` until the window rolls forward:

```
sent_in_window = COUNT(logs WHERE provider = X
                       AND id != this_notification
                       AND ((status = 'sending' AND lease_expires_at > NOW())
                            OR ((status = 'sent' OR reached)
                                AND delivered_at >= NOW() - window_minutes)))
if sent_in_window >= rate_limit_count:  suppress (log "rate_limited")
else:                                   send
```

Rate limiting is **per provider**, so different destinations can have different limits. Rough starting points: email 10–20/hour (respect Gmail/Office 365 limits); a relay to Slack ~1/second; Home Assistant usually needs none. An outage the limit dropped is not lost while it goes on: the provider is told once its window has room, counting what the provider was sent within the window and what still awaits it, so a full window never fills with repeats. If important notifications get suppressed, raise the count or window, or split critical alerts onto a separate higher-limit provider.

______________________________________________________________________

## Common workflows

**Email for all alerts.** Settings → Notifications → Add Provider → **Email**. Configure SMTP (see the Gmail example above), set a Friendly Name, tick **Ticked on new alerts**, **Add Provider**, then **Test**. New alerts now pre-select it.

**Send to Slack.** Slack takes only its own message shape, so put a relay between: in an automation tool, make a flow that starts from a webhook and posts `{"text": …}` to a Slack [incoming webhook](https://api.slack.com/messaging/webhooks) (see [Webhook](#webhook-http-post)). Add a **Webhook** provider whose Post URL is the flow's, **Test** it, and attach it to the alerts you want in Slack.

**Integrate Home Assistant.** In HA, create an automation with a **Webhook** trigger and note its `webhook_id`. In LuxSwirl, add a **Home Assistant** provider with Post URL `https://your-ha.com/api/webhook/<webhook_id>`. Attach it to alerts. Read the nested `data` payload in the automation (see the example above).

**Tiered alerting.** Create providers per channel (e.g. Email = team list, Slack = webhook to a relay, PagerDuty = email to its integration address), then attach different combinations per alert:

```
Staging API Down     → Email only,                 5 failures,  resend 120m
Production API Down  → Email + Slack + PagerDuty,   1 failure,   resend 15m, max 5
SSL Expiring         → Email only,                  [30,14,7]d,  resend 1440m
```

Critical production issues escalate to multiple channels immediately; lower-priority alerts stay on email.

______________________________________________________________________

## Troubleshooting

| Symptom                               | Causes and fixes                                                                                                                                                                                                                        |
| ------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Alert fires, no notification**      | Provider disabled (re-enable); provider not attached to the alert (edit alert); alert disabled; relationship snoozed (un-snooze); deduplicated (adjust resend interval); rate-limited (raise limit). Check the log status to tell which |
| **Email "Failed" / connection error** | Wrong username/password (Gmail needs an app password); wrong host/port; try a different Security option; firewall blocking SMTP from the server; TLS cert error → temporarily enable **Ignore TLS Error** to confirm, then fix the cert |
| **Webhook 4xx/5xx**                   | `400` wrong body preset (try json vs form); `401` missing/incorrect auth header (`{"Authorization": "Bearer …"}`); `404` wrong URL (test with `curl`); `500` destination error (check its logs); timeout → raise the timeout            |
| **Snooze not stopping notifications** | A different alert on the same check is still active (snooze each); the 15-minute snooze expired (extend); a different check with a similar name is firing (verify the check ID in the log)                                              |
| **Rate limit too aggressive**         | Raise `rate_limit_count` or the window; or create a separate high-limit provider for critical alerts only; or set the count to `null` (unlimited)                                                                                       |
| **HTML email shows tags**             | The client doesn't render HTML — the plain-text fallback is also sent; use a modern client or whitelist the sender                                                                                                                      |

______________________________________________________________________

## Security

**Credential storage.** Provider credentials — SMTP passwords and webhook auth tokens — are stored in the provider's `config` (JSONB) and are **not currently encrypted at rest** (unlike agent credentials and check database credentials, which are). Keep database access controlled, use app-specific passwords and short-lived webhook tokens, and rotate them regularly.

**SMTP.** Always use STARTTLS or SSL/TLS for external servers — never `None` over the internet — and authenticate with a username/password (an app password for Gmail). Only disable TLS verification for testing.

**Webhooks.** Always use HTTPS URLs and carry auth tokens in headers; verify the destination is trusted before saving.

**Notification content.** Notifications include the check target and error text, so avoid leaking internal hostnames to external channels — use generic check names for public destinations and sanitize error messages that could contain sensitive data.

______________________________________________________________________

## Related

- [Alerts](alerts.md) — the alerts that fire these notifications
- [Checks](checks.md) — the **Depends On** field behind cascade suppression
- [Settings](settings.md) — where providers live
