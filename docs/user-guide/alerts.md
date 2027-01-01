# Alerts

Alerts define when and how notifications are triggered. When a check fails, exceeds a threshold, has an SSL certificate expiring, or stops reporting, or when an agent goes offline, alerts evaluate the condition and send notifications through configured providers.

Alerts provide trigger conditions (status changes, latency thresholds, SSL-expiry warnings, missing data, offline agents), intelligent de-duplication, recovery notifications, global or per-check scope, custom message templates, and snooze.

**Access:** **Settings → Alerts**, for an admin. An editor makes and changes alerts over the [admin API](admin-api.md) or [MCP](mcp.md). Each alert shows as a card with a status badge, trigger-type badge, scope indicator, provider count, and toggle/edit/delete actions.

Alerts about LuxSwirl itself (an agent near its limits, a provider that fails), and the page that says whether anybody would be told, are in [Alerting](alerting.md).

______________________________________________________________________

## Trigger types

A trigger type is **immutable** after creation — to use a different one, create a new alert. ("Repeated Failure" is a legacy alias for Status Change, functionally identical.)

| Trigger                    | Fires when                                 | Key configuration                                        |
| -------------------------- | ------------------------------------------ | -------------------------------------------------------- |
| **Status Change**          | A check fails N times in a row             | `consecutive_failures` (1–100, default 3)                |
| **Latency Threshold**      | A result's latency meets the comparison    | `operator` (`>`, `>=`, `<`, `<=`, `==`) + threshold (ms) |
| **SSL Certificate Expiry** | A certificate falls within a day-threshold | One or more of 7, 14, 21, 30, 60, 90 days                |
| **No Data**                | A check stops reporting                    | `missed_intervals` (1–100, default 3)                    |
| **Agent Offline**          | An agent stops sending heartbeats          | `missed_intervals` (1–100, default 3)                    |

### Status Change (check down)

Triggers when a check fails (goes down).

- **Consecutive Failures** (1–100, default 3): how many failures in a row before triggering. Setting 1 fires on the first failure; 3 requires three in a row. A [heartbeat](heartbeats.md) triggers it at its first missed call, whatever the number.
- **Behavior:** counts consecutive failures only and resets the counter on any success — so fail → succeed → fail restarts the count. A recovery notification is sent when the check comes back up (if enabled), only after the alert notified the outage: failures fewer than the count end silently.

```
Alert: "Production API Down"   Trigger: Status Change   Consecutive Failures: 3
→ fires after 3 consecutive failures of the Production API check
```

### Latency Threshold

Triggers when response time crosses a millisecond threshold.

- **Operator** (default `>`): `>`, `>=`, `<`, `<=`, `==`.
- **Threshold (ms)**: minimum 1 (1000 = 1 second).
- **Alert when a check is degraded**, in place of a number: each check goes by its own [Degraded Over](checks.md#latency-limits) limit, and one with none is never told of. It tells of a check that is up and slow, and of nothing while the check is down: that is a status alert's to tell, so with both alerts on a check each event is told once. Leave this alert out, and degraded checks are shown and nobody is notified.
- **Beside a check's Down Over limit:** a run slower than the check's [Down Over](checks.md#latency-limits) limit fails, which a status alert tells of as down. An alert with a number of its own adds nothing when everyone it notifies was told of that outage; otherwise it tells of the slow run itself.
- **Behavior:** evaluates every result and fires while a latency meets the comparison (subject to de-duplication); a recovery notification fires when the latency is back on the acceptable side, even though the check itself succeeded throughout. A result with no latency (a timeout) neither starts nor ends a breach. Editing the threshold during a breach keeps it: the next result is judged against the new value, and if it is now on the acceptable side, the recovery is sent.

```
Alert: "API Slow Response"        Operator: >   Threshold: 1000ms
→ fires when the API responds slower than 1 second

Alert: "Query Suspiciously Fast"  Operator: <   Threshold: 10ms
→ fires when a query completes in under 10ms (possible caching bug or wrong query)
```

### SSL Certificate Expiry

Triggers when an SSL certificate expires within a selected number of days. Applies to checks that report certificate data: HTTP and JSON checks of an https address, and TCP checks with [TLS](checks.md#3-tcp) on. (A JSON check reports it from an agent of 2027.01.0 or later.)

- **Day thresholds** (checkboxes, multi-select): 7, 14, 21, 30, 60, 90. Fires when the cert is within ANY selected threshold.
- **Escalation bands:** each selected threshold is a band; a new notification fires the moment the cert crosses into a *tighter* band, regardless of `resend_interval`. Within a band, `resend_interval` controls re-notification. One recovery notification fires when the cert is renewed past all thresholds (`notify_on_recovery`, default true); with it off, the renewal still ends the warning, so the next certificate to expire is announced.
- **Several agents, one certificate:** agents that run the same check can see different certificates while a renewal reaches one server and not the next. Each certificate near its expiry is announced once in each band, whichever agents see it, and one recovery comes once every reporting agent sees a renewed one. An agent whose check fails sees none, so the recovery waits for it. An agent that stopped reporting holds nothing back once it counts as silent (three of the check's intervals and a minute). A reminder (`resend_interval`) is for the one that expires soonest. A certificate renewed inside the band (a 90-day one with a 90-day threshold) stays the same warning.
- **Unreadable expiry:** when a certificate is reported but its expiry date cannot be read, the alert fires once (state `ssl:unknown`) saying so and quoting the date it got, since it cannot watch that certificate. A recovery fires when the expiry can be read again and is outside every band.
- **What it says:** every SSL notification carries a detail line ("SSL certificate expires in 5 days", "expired 3 days ago", "could not be read"), shown in the email, sent as `detail` to webhooks and Home Assistant, and available to templates as `{{DETAIL}}`. Only the renewal is a recovery; a warning while the check itself succeeds is not.

With `thresholds: [7, 14, 30]` and no resend interval, a cert aging from 60 days to expiry produces:

| Days remaining | Band                     | Notification                 |
| -------------- | ------------------------ | ---------------------------- |
| 60             | safe (`ssl:ok`)          | —                            |
| 30             | crossed into 30-day band | **fires** (state transition) |
| 25             | still in 30-day band     | skip (same state)            |
| 14             | crossed into 14-day band | **fires** (tighter band)     |
| 10             | still in 14-day band     | skip                         |
| 7              | crossed into 7-day band  | **fires** (critical)         |
| 3              | still in 7-day band      | skip                         |
| renewed to 90  | back to safe             | **fires** (recovery)         |
| unreadable     | `ssl:unknown`            | **fires** once               |

If you set `resend_interval_minutes: 1440` (one day), the operator also gets a reminder every 24 hours within the current band. **Best practice:** select multiple thresholds (30, 14, 7) for escalating signals; add a resend interval only if you want daily/weekly nags between escalations.

```
Alert: "SSL Certificate Expiring Soon"   Trigger: SSL Certificate Expiry
Thresholds: [7, 14, 30] days   Resend Interval: 1440 minutes
→ fires at 30 days (first warning), 14 days (escalation), 7 days (critical),
  with a daily reminder in the current band, and one recovery notice on renewal
```

### No Data (check stopped reporting)

Triggers when a check that should be running has reported nothing for a while. The other triggers evaluate each incoming result, so none of them can notice that results stopped arriving. This one is evaluated by the server every minute (the **Evaluate Silence Alerts** scheduler job).

- **Missed Intervals** (1–100, default 3): a check is silent once its newest result is older than this many of its intervals plus one minute's grace for the agent's report batching. A 60-second check with the default is silent after 4 minutes; a check that has never reported counts from when it was created. The age is read by the server's clock: an agent whose clock runs slow stamps its results old, and the server adds back how far behind it is.
- **Which checks:** only a check that is enabled and that an active agent is to run. A check whose agents are all paused, disabled, archived, pending or rejected is not expected to report and never fires. A replicate check is silent only when no agent reports it. A distribute check that moved to another agent because its agent went offline or shut down counts from the new agent's first heartbeat after the move (when it learns of the check), so it has a full threshold to report it.
- **Behavior:** one notification per silence, then the resend settings apply; a recovery notification fires when results arrive again (if enabled). Snoozing the alert for a check silences it like any other trigger.
- **Agent offline:** when every agent that runs the check is offline, the silence belongs to the agent. The check's notification is recorded as **suppressed** (visible in the notification log) instead of sent, so an agent with a hundred checks produces one Agent Offline notification, not a hundred No Data ones. Once the agent is back, a check that still reports nothing notifies as its own silence. A silence already notified stays notified while its agent restarts, so its recovery still goes out.
- **Without providers:** an alert with no notification provider attached is not evaluated.
- **An alert that fails to evaluate** is skipped for that run while the others go ahead. The error is logged, and the job's run in the **Scheduler** page's Execution History counts it under `failed`.

### Agent Offline

Triggers when an active agent stops sending heartbeats. Evaluated every minute alongside No Data.

- **Missed Intervals** (1–100, default 3): an agent is offline once its newest heartbeat is older than this many of its heartbeat intervals plus one minute's grace. With the default 5-second heartbeat that is 75 seconds.
- **After a restart of LuxSwirl:** nothing can report while the server is down, so an agent counts as offline, and a check as silent, only once the server has been up for that whole time again. One that is really down is told of then.
- **Which agents:** the active agents that run any of the alert's checks, or that a distribute check may run on. A global alert therefore covers every active agent that has checks, and an agent whose distribute checks moved to another while it is offline is still watched.
- **Behavior:** one notification per outage (status **OFFLINE**), the resend settings while it lasts, and a recovery notification on the next heartbeat (if enabled). The notification log lists it under the agent's name.
- **A site's link:** an agent can [depend on a check](agents.md#depends-on) that another agent runs; its silence is held while that check is down, and told if the agent is still silent once it is back.

```
Global: "Agent Offline"  · Agent Offline, 3 missed  · Email
Global: "Check Silent"   · No Data, 3 missed        · Email
→ an agent that dies sends one OFFLINE notification; its checks' silences are suppressed
→ a check whose target hangs the agent, while the agent heartbeats, sends NO DATA
```

______________________________________________________________________

## Scope: global vs specific

Scope is **immutable** after creation.

|            | Global                                                              | Specific                                                     |
| ---------- | ------------------------------------------------------------------- | ------------------------------------------------------------ |
| Applies to | **All** checks, whenever they were made                             | Only the checks you select                                   |
| New checks | Covered automatically                                               | **Not** assigned automatically                               |
| Pros       | No manual assignment; new checks covered; simple; nothing forgotten | Precise control; less noise; per-team/per-tier alerts        |
| Cons       | Can generate more notifications; less granular                      | Must update when adding checks; risk of forgetting to assign |

```
Global:   "Any Service Down"      · Status Change, 3 failures · Email, Webhook
          → every check triggers it after 3 consecutive failures

Specific: "Customer Portal Down"  · Status Change, 1 failure  · PagerDuty, Email
          → fires only for customer-portal-http, customer-api-endpoint, customer-login-service
```

| Use case                                   | Recommended scope |
| ------------------------------------------ | ----------------- |
| All services must alert on failure         | Global            |
| Different teams monitor different services | Specific          |
| New checks added frequently                | Global            |
| Different SLAs per service tier            | Specific          |
| Simple, catch-all monitoring               | Global            |
| Granular, targeted alerting                | Specific          |

**What a global alert covers.** Every check, those that exist when it is created or enabled and those made later, by any path. It is decided when each result is evaluated, from the check as it is then. Two things narrow it:

- **Check filters** (`check_filters`, set through the [admin API](admin-api.md#alerts) or MCP; the form does not show them and keeps them on save): agents, check types, names (`*` and `?` are wildcards), tags, and tags to leave out (`exclude_tags`). A check must match every filter given, have all the `tags` named and none of the `exclude_tags`: `{"exclude_tags": ["quiet"]}` alerts on every check but the ones tagged `quiet`, those made later included. A check that gains or loses a tag comes under the alert, or leaves it, at its next result.
- **One check switched off:** untick the alert on the check's form, when creating, cloning or editing it (the bulk URL form switches it off for every check it makes). It stays off for that check until ticked again. A snooze is per check in the same way; a check switched off cannot be snoozed, and ticking it again starts with no snooze.

The check forms show every global alert ticked unless it is switched off for the check. One with filters is ticked too, and says which: whether it applies depends on the check as it is saved. An alert created while a form was open is not switched off by saving it.

**A check already down** when an alert starts to cover it is notified at its next failed result, once: the results stored before count toward its consecutive failures.

A **specific alert with zero checks** is valid — it won't fire until checks are assigned (via the alert form or the Checks page). Only an admin can give an alert a synthetic check: an editor's alert that names one is refused (`403`) and nothing is created. Everything else about an alert (editing, disabling, deleting, a global alert's reach) stays with editors, whatever its checks. **Common pattern:** one global baseline ("any check down after 5 failures") plus specific alerts for critical services ("production API down after 1 failure").

______________________________________________________________________

## Creating an alert

Click **New Alert** to open the creation panel.

**Basic information:** **Name** (required, 3–255 chars) and **Description** (optional, ≤500 — document intent and team ownership).

**Trigger configuration:** pick the **Trigger Type** (immutable) and its fields — Consecutive Failures (Status Change), Operator + Threshold (Latency), Day Thresholds (SSL), or Missed Intervals (No Data, Agent Offline).

**Scope:** **Global** (default, all checks) or **Specific** + a **Select Checks** list (checkboxes, format `{agent_id}:{check_display_name}`). A specific alert with no checks is allowed.

**Notification providers:** check one or more configured providers (each shown with its friendly name and type). Providers marked default-enabled are pre-checked. Notifications go to **all** selected providers in parallel; if one fails, the others still send. If none exist, a link points to Settings → Notifications.

**Notification settings:**

| Setting                       | Default | Behavior                                                                                                                                                                                        |
| ----------------------------- | ------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Resend Interval (minutes)** | blank   | Blank = notify only on status change (never resend). Set = resend every N minutes while the condition persists. A check can ask for its own: see [A check's own resends](#a-checks-own-resends) |
| **Max Resends**               | blank   | Blank/0 = unlimited (respecting the resend interval). Set = stop after N reminders to each provider                                                                                             |
| **Notify on Recovery**        | checked | When checked, also notify when the check recovers (down → up)                                                                                                                                   |

```
Resend Interval: 30m   Max Resends: 4   Notify on Recovery: true
10:00 fail    → notification #1
10:30 down    → #2 (resend 1)
11:00 down    → #3 (resend 2)
11:30 down    → #4 (resend 3)
12:00 down    → #5 (resend 4, MAX REACHED)
12:30 down    → (no notification, max reached)
13:00 recover → recovery notification
```

#### A check's own resends

**Resend Notification After**, on the check's form (`resend_notification_after`, 1 to 100), has a Status Change alert send an outage of that check again once the check has failed that many times in a row since the last notification. It goes on beside the alert's Resend Interval, and works where that is blank:

- Whichever is due first sends the notification, and both counts start again from it.
- Of a check that several agents run, each agent's failures are counted on their own: the first agent to reach the number has the outage sent again, once.
- A run its retries saved is no failure. Latency, certificate, No Data and Agent Offline alerts go by the interval alone, and a heartbeat has no such setting.

```
Check: every 60s, Resend Notification After 5   Alert: Resend Interval blank, Max Resends 2
10:00 fail    → notification #1
10:05 down    → #2 (fifth failure since #1)
10:10 down    → #3 (MAX REACHED)
10:20 recover → recovery notification
```

#### Who is told, and when

Each provider of an alert is judged by itself, so one that is down or refuses costs the others nothing, and theirs cost it nothing:

- **First notice.** A provider is owed the outage's first notice until it gets it. One that was down, switched off or over its rate limit is told at the check's next failed result once it can be, whether or not the alert resends. One put on the alert during the outage is owed it in the same way while the outage has reached nobody. Once another provider was told, it is told when a reminder would next be due, or sooner with the next notification any other provider is sent. With neither, it hears only of the end.
- **Reminders.** Once told, it is due a reminder when the Resend Interval has passed, or the check has failed as often as it asks, since that provider was last told. A notification delivered more than a minute after it was decided counts from its delivery.
- **Max Resends** counts the reminders that reached that provider. One that was refused, dropped or never decided uses none up.
- **A provider that is down** has one notification waiting, however long it is away, and is sent no other until that one ends.
- **A provider that refused**, or could not be reached in five attempts, is tried again an hour after that notification was decided, or after the Resend Interval when that is shorter. A first notice it is still owed goes sooner, with the next one any other provider is sent.
- **A rate limit with no room, a snooze and a maintenance window** put off what is due, and count for nothing. It is sent once they are over, if the outage still goes on.
- **The recovery** goes to every provider of the alert once, when any was told of the outage.

**Custom templates (optional):** a **Custom Subject** and **Custom Message** with variables: `{{NAME}}` (check name), `{{STATUS}}` (`UP`, `DOWN`, `NO DATA` or `OFFLINE`), `{{EMOJI}}` (what the alert found, as an emoji), `{{HOSTNAME_OR_URL}}` (target), `{{LATENCY}}` (ms). Blank uses the defaults: a subject such as `🔴 DOWN: Production API - Connection timeout`, and a message with the check's name, status, target, latency, error and timestamp. [Notifications → Email](notifications.md#email-smtp) lists every default subject, and [Notifications → Templates](notifications.md#templates-and-variables) every variable. Example subject: `{{EMOJI}} {{NAME}} - {{HOSTNAME_OR_URL}}`.

**Enable this alert:** checked by default; a disabled alert exists but doesn't evaluate or send.

After creation, a global alert covers every check, existing ones included, a specific alert the selected ones, and it begins evaluating on the next result.

______________________________________________________________________

## Editing and deleting

**Editable:** name, description, trigger configuration values (failures count, threshold, SSL days), notification providers, notification settings, custom templates, enabled state. Changes take effect on the next check result.

**Not editable** (the edit form shows these as read-only): **trigger type** (it fundamentally changes evaluation), **scope**, and **check assignments** (manage on the Checks page).

**Deleting** an alert (confirmation required) removes the alert configuration, its alert–check mappings, and its alert–provider mappings. It does **not** delete the checks, the providers, or the historical notification logs (kept for audit).

**Enable/disable** via the card toggle is instant (no confirmation): a disabled alert keeps its configuration but doesn't evaluate or send — useful while investigating a noisy alert or testing providers. For planned work, use a [maintenance window](maintenance.md).

______________________________________________________________________

## Evaluation and de-duplication

A check that several agents run (Replicate) is **down** while any agent that runs it has a failing latest result, and **up** once every such agent's latest result succeeds; a latency threshold is breached while any of their latest latencies breaches it. An agent that stopped reporting keeps the check as it last saw it (the **No Data** and **Agent Offline** alerts tell of the silence), but an alert set to each check's own limit goes by the agents that still report, as the pages do; one no longer assigned to the check (paused, disabled, untagged, or a distributed check's former owner) does not count. Consecutive failures are counted per agent, and a latency breach is told with the latency, and agent, that breaches it most.

Every check result the server stores is evaluated against all applicable alerts: every enabled global alert whose filters match the check, plus the enabled specific alerts assigned to it, unless the alert is switched off or snoozed for that check. The evaluation runs in the server's alert decision worker, shortly after the agent's report is stored, never while the agent waits: each check's results are evaluated oldest first, and a result older than one of the same agent already evaluated is skipped, so a check that is up never ends with its alert down. The agents of a replicate check are each evaluated in their own order, whatever the others' timestamps say: an outage only one of them sees is told. A check one agent runs at a time (Manual, Distribute) is evaluated in the order of the agent that runs it, and results from another agent of its pool never hold that one's back. A check with no enabled alert has nothing evaluated; an alert attached to it later evaluates the results stored after. De-duplication then decides whether to actually send, and the notification is delivered unless, by then, its provider, alert or check was disabled, deleted or taken off the alert, or the pair was snoozed (logged as **Suppressed** with the reason).

**Rules:**

1. **Always send on a status change** (down → up or up → down).
1. **A new outage is a change too:** once the check came back, the next outage or breach is announced, whether or not the recovery was (`notify_on_recovery` off). A recovery that is not announced is logged as **Suppressed** with *Recovered; recovery not announced*.
1. **An outage a provider was not told of is announced to it late, once, if it goes on.** The provider was disabled, the pair was snoozed just before the delivery, the delivery failed for good, or the provider's rate limit dropped it. A delivery that failed but was received by somebody, or may have been, told it: an email some recipients were refused, a request the endpoint took without answering in time. It is announced at the check's next failed result (a silence, at the next minute's evaluation) once the provider can be tried ([Who is told, and when](#who-is-told-and-when)). An outage that ends before anyone was told sends neither its start nor its recovery. A certificate warning is announced late in the same way, while the certificate stays in its band; once the certificate is renewed, neither the warning nor the renewal is sent if nobody was warned.
1. **Switched on again, an alert starts afresh:** enable it, or tick it for a check again, and an outage, breach, silence or expiring certificate it finds is announced, one it had told of before it was switched off included. If that one has ended instead, its recovery is sent (if enabled), and one whose first notification has reached nobody and is still on its way is told once, when it arrives. An offline agent the alert went on watching through another of its checks is not announced again. The log shows where, as **Suppressed** with *Alert switched on again*. To pause an alert without that, snooze it.
1. **An outage that was over when it arrived is not told.** An agent cut off from the server keeps its results and sends them once it is back. One that failed and recovered meanwhile sends neither its start nor its recovery, however the check is assigned and whichever of the agent's reports arrives first: it is in the check's history, and in `what_happened`. An outage still going on is always told, and one told before the cut gets its recovery, even when another has begun since (that one is then told as a new outage). While the agent says that stored results are still to follow, the server waits with the alerts of its checks until it has them all, seconds for most cuts and fifteen minutes at most (a check that several agents run is not told to have recovered meanwhile); if the newest result is itself one it could not send in time, it waits for a newer one, about a minute more than the agent's report interval, before it takes it as how the check is. A short outage reported in time is told with its recovery, as ever. An agent from an earlier release says none of this: its results over ten minutes old when it sent them are taken as late, and for a shorter cut which report arrives first still decides whether an outage that ended is told.
1. **For the same status:** resend after `resend_interval_minutes` elapses, or after the check's own `resend_notification_after` failures, whichever comes first; never when both are blank. `max_resends` caps the reminders each provider gets in one outage; a late announcement is not one of them.

```
Scenario 1 — status change
  10:00 fail    → notification
  10:05 down    → none (same status, within window)
  10:10 recover → recovery notification

Scenario 2 — resend interval = 30m
  10:00 fail → #1   10:05 → none   10:30 → #2   11:00 → #3   11:10 recover → recovery

Scenario 3 — no resend (interval = NULL)
  10:00 fail → notify   10:05/10:30/11:00 down → none (never resends)   11:10 recover → recovery

Scenario 4 — resend = 15m, max_resends = 3
  10:00 #1   10:15 #2   10:30 #3   10:45 #4 (max)   11:00 none   11:30 recover → recovery
```

### Snooze

Snooze temporarily pauses notifications for one **alert–check relationship** — other alerts watching the same check, and the same alert on other checks, are unaffected. Monitoring and data collection continue. From the **Notifications** logs page: click **Snooze** (adds 15 minutes; the button shows remaining time like `1h 30m`); click again to extend by 15 more; **un-snooze** to resume immediately. There's no maximum (keep extending).

```
Alert "API Down" assigned to api-prod-01, api-prod-02, api-staging
  snooze "API Down" for api-prod-01 → that pair is silenced
  api-prod-02 fails → still notifies (different check)
  another alert on api-prod-01 → still notifies (different alert)
```

### Maintenance windows

A [maintenance window](maintenance.md) holds the notifications of every alert about the checks and agents it covers, once or every week. An outage inside it is never sent; one still going on when it closes is sent then, and so is the recovery of one sent before it.

### Dependency suppression

If a check declares a **Depends On** parent, then while the parent is down, the child's alerts are written to the log as `suppressed` ("Suppressed: parent check '\<name>' is down") instead of delivered — one root-cause alert replaces a storm of downstream ones. The parent can depend on a check of its own, up to 8 in a chain (switch → hypervisor → VM → service): a check stays quiet while any of those above it is down, and the log names the one furthest up as its first notification was held (an AI assistant's `explain_alerts` names every one that is down now). Configure it on the check (see [Checks → Depends On](checks.md)); alerts resume automatically when every check above has recovered, so one that is still down then is told on its next failing result, unless what it depends on is down in its turn. A failure that began while the parent's own run was still being retried is held too, and the log says that the parent "has only just come back". A parent that comes back and fails again, over and over, stops holding a check at the third of the check's failing results (of its last 200; of a check that runs a few times a day below one that runs every few seconds, of its last ten or more) that follows a return, however seldom the check runs, so a real outage under a flapping parent is told. The rule is the same for Status Change, Latency Threshold and SSL Expiry alerts. A No Data alert has its own (above), and an Agent Offline alert goes by the check its [agent depends on](agents.md#depends-on). The parent is down while it is enabled and an agent that runs it now has a failing latest result, no older than its silence threshold (three of its intervals plus a minute) before the child's result (a Distribute parent that has just moved to an agent with no result yet is judged by its pool's newest): a parent that is disabled, that no agent runs, or that stopped reporting mutes nobody, and hides nothing: one above it that is down still mutes. A child that was already down before its parent's outage, and is still down after it, is the same outage: it is not announced again.

______________________________________________________________________

## Notification content

When an alert fires it sends:

- **Check:** name, type (ping/http/tcp/…), target, agent id and name.
- **Status:** current status (success/error), success flag, error message and type, HTTP status code (HTTP and JSON checks).
- **Performance:** latency (ms), execution timestamp.
- **Alert:** name, description, recovery flag.
- **Custom templates:** custom subject/message if configured.

Formatting is per provider (email HTML with a plain-text fallback, webhook and Home Assistant JSON). Example email:

```
Subject: 🔴 DOWN: Production API - Connection timeout after 30 seconds

🔴 DOWN: Production API

Check: Production API
Type: http
Target: https://api.example.com/health
Status: 🔴 DOWN
Latency: N/A
Agent: prod-agent-01
Timestamp: 2024-01-15T14:32:01+00:00
Error: Connection timeout after 30 seconds
Detail: N/A
```

It **never** includes credentials, API keys, or passwords. Because targets and error text are included, avoid exposing internal hostnames in checks whose alerts go to external channels (use generic names for public-facing notifications, and sanitize error messages that could carry sensitive data).

______________________________________________________________________

## Filters

Filter the Alerts list by **Status** (All / Enabled / Disabled), **Scope** (All / Global / Specific Checks), and **Per Page** (10/25/50/100, default 50). Filters persist in the URL (`/alerts?page=1&per_page=50&is_enabled=true&is_global=false`) so filtered views are bookmarkable and shareable.

______________________________________________________________________

## Common workflows

### Set up basic alerting

1. Settings → Notifications → create at least one provider (Email, Webhook, Home Assistant).
1. Alerts → **New Alert**: Name "Any Service Down", Trigger Status Change, Consecutive Failures 3, Scope Global, select your provider(s), Resend Interval 60, Max Resends blank, Notify on Recovery checked → **Create**.
1. → You're notified when any check fails 3× in a row, with hourly reminders while it stays down.

### Alert on critical services only

1. Tag critical checks with `critical` (Checks page).
1. Create a Specific alert: Status Change, 1 failure, scope = the critical checks, provider = PagerDuty, Resend 15m, recovery on.
1. Create a separate Global alert for the rest: Status Change, 5 failures, provider = Email, Resend 120m, recovery on.
1. → Critical services page immediately via PagerDuty; everything else emails after 5 failures.

### SSL certificate monitoring

1. Ensure HTTPS checks exist, or TCP checks with **TLS** on for ports that serve no website.
1. Create an alert: SSL Certificate Expiry, thresholds 30/14/7, Scope Global, provider Email, Resend 1440m, recovery on.
1. → First warning at 30 days, daily reminders as expiry nears, stops on renewal.

### Performance-degradation monitoring

1. Identify performance-sensitive checks.
1. Create a Specific alert: Latency Threshold, Operator `>`, Threshold 1000ms, scope = customer-facing APIs, provider = the engineering team's email, Resend 30m.
1. → An email when those APIs respond slower than 1s, with 30-minute reminders.

### Maintenance-window silencing

- **Planned work:** open a [maintenance window](maintenance.md) for the hosts, checks or tags concerned. It holds every alert about them, closes by itself, and what is still down then is sent.
- **One alert on one check, for a while:** snooze it (Notifications page).
- **One alert everywhere:** disable it (toggle on the card), and enable it after.

### Team-specific alerting

1. Tag checks by team (`team-platform`, `team-data`, …).
1. Create a provider per team (a team address, a team webhook).
1. Create a Specific alert per team scoped to its tagged checks → each team only receives its own alerts.

______________________________________________________________________

## Troubleshooting

| Symptom                                                   | Causes and fixes                                                                                                                                                                                                                                                                                                                                                                      |
| --------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Alert not firing**                                      | Alert disabled; alert–check mapping disabled / check not assigned (specific); snoozed; in a [maintenance window](maintenance.md); `consecutive_failures` not yet reached; no providers attached; provider disabled or deleted; de-duplication within the resend window; **parent check down** (log shows `suppressed`); or the check isn't actually failing (verify on the Dashboard) |
| **Too many notifications**                                | Raise `consecutive_failures` (1→3/5); increase the resend interval (15→60/120m); set `max_resends`; disable Notify on Recovery; snooze acknowledged issues; configure **Depends On** for groups behind a shared upstream; review/narrow global alerts; delete redundant overlapping alerts                                                                                            |
| **Notifications delayed**                                 | Long check interval (shorten for critical); agent batches reports (`report_interval`, ~10s); `consecutive_failures` adds `N × interval` before firing; network or provider-API latency (check the log send times)                                                                                                                                                                     |
| **Recovery notification not sending**                     | `notify_on_recovery` is off; alert evaluated before the check succeeded (wait a cycle); or the check is flapping and recovery was de-duplicated                                                                                                                                                                                                                                       |
| **Template variables literal** (`{{NAME}}` shows as text) | Use double curly braces, exact case; confirm the template was saved                                                                                                                                                                                                                                                                                                                   |
| **Snooze not working**                                    | Snoozed only one of several alerts on the check (snooze each); the 15-minute snooze expired (extend); a global alert is still firing; verify the check ID in the log                                                                                                                                                                                                                  |

______________________________________________________________________

## Performance

Every check result evaluates all applicable alerts, and consecutive-failure triggers query history — so prefer specific alerts over many broad globals, avoid overly complex logic, and consolidate redundant alerts. Notifications are delivered by a worker after the result is stored, never while the agent waits, each provider on its own, so one slow/failed provider doesn't block the others (watch the Notification Logs for slow providers and for rows left **Retrying**; see [Notifications](notifications.md)). Notification logs grow over time (with automatic retention) — see [Database Health](database-health.md).

______________________________________________________________________

## Permissions

The **Settings → Alerts** page is an admin's. Over the admin API and MCP an **Editor** or **Admin** creates, edits and deletes alerts, and a **Viewer** reads them.

______________________________________________________________________

## Related

- [Checks](checks.md) — the checks that trigger alerts, and the **Depends On** dependency field
- [Maintenance windows](maintenance.md) — holding notifications during planned work
- [Notifications](notifications.md) — managing providers, logs, templates, and snoozing
- [Settings](settings.md) — default per-page and alert settings
- [Dashboard](dashboard.md) — viewing check status and the conditions that trigger alerts
