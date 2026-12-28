# Heartbeats

A heartbeat watches a job that LuxSwirl cannot look at: a nightly backup, a cron job, a certificate renewal. The job calls an address of its own when it ends. When no call comes in time, the check goes down, and its alerts say so.

**Access:** **Status** in the sidebar, then **New Heartbeat**. Making and changing one takes an editor.

______________________________________________________________________

## Setting one up

1. Choose **New Heartbeat**. Say how often the job runs, and how late it may be.
1. Copy the command it shows, and add it to the end of the job.
1. Run the job once. The check goes from unknown to up.

| Field                     | Default | Notes                                                                                                     |
| ------------------------- | ------- | --------------------------------------------------------------------------------------------------------- |
| **Name**                  | —       | One of a kind among heartbeats                                                                            |
| **Runs every**            | 1 day   | 1 minute to 31 days                                                                                       |
| **May be late by**        | 1 hour  | 1 minute to 7 days. Longer than the time the job takes varies by, or a slow night looks like a missed one |
| **Tags**, **Description** | —       | As any check's                                                                                            |

An alert that covers every check covers a heartbeat too. Put any other on it when you make the alert, in **Settings → Alerts**. A missed call is stored as a failure, so a **Status Change** alert tells of it and a **No Data** one does not. It is told at the first missed call or failed run, whatever number of failures in a row the alert waits for: the grace is what a late call is allowed. The alert's resend interval says how often an outage is told again while it lasts; a heartbeat has no resend setting of its own.

## Calling it

Send a `POST` to the address when the job ends well, and to the address with `/fail` after it when it does not.

**cron**

```bash
0 2 * * * /opt/backup.sh && curl -fsS -m 10 --retry 5 -X POST https://luxswirl.example.com/api/v1/ping/<token>
```

**A script that also reports its failures at once**

```bash
#!/bin/sh
address=https://luxswirl.example.com/api/v1/ping/<token>
if /opt/backup.sh; then end=""; else end="/fail"; fi
curl -fsS -m 10 --retry 5 -X POST "$address$end"
```

**systemd**, in the job's service:

```ini
[Service]
Type=oneshot
ExecStart=/opt/backup.sh
ExecStartPost=/usr/bin/curl -fsS -m 10 --retry 5 -X POST https://luxswirl.example.com/api/v1/ping/<token>
```

**Windows Task Scheduler**, as the last line of a PowerShell script:

```powershell
Invoke-RestMethod -Method Post -Uri https://luxswirl.example.com/api/v1/ping/<token>
```

| Answer | Means                                                                                                                        |
| ------ | ---------------------------------------------------------------------------------------------------------------------------- |
| `200`  | The call is recorded                                                                                                         |
| `404`  | No heartbeat has this address: it is wrong, or was replaced or deleted                                                       |
| `405`  | The call was not a `POST`. Opening the address in a browser does nothing, so a chat's link preview never says that a job ran |
| `429`  | More than 30 calls in a minute                                                                                               |
| `503`  | The call was not taken, for one because its check is being changed: send it again, as `curl --retry` does                    |

### Say why it failed

Send the job's log with the `/fail` call, and the alert carries the end of it:

```bash
#!/bin/sh
address=https://luxswirl.example.com/api/v1/ping/<token>
if /opt/backup.sh > /tmp/backup.log 2>&1; then
  curl -fsS -m 10 --retry 5 -X POST "$address"
else
  tail -n 50 /tmp/backup.log | curl -fsS -m 10 --retry 5 --data-binary @- "$address/fail"
fi
```

The last 4 KB are kept, from the start of a line where it can be, as plain text: colors and control characters are dropped. Cut a log by its lines, as `tail -n` does, never by its bytes (`tail -c`): half a password is not recognized as one. A short log needs no `tail`, but a web server in front refuses a body over its limit (10 MB with the nginx LuxSwirl ships), and the call with it. A web server in front also waits for the whole of it, so a call cut off halfway is heard only if it is sent again, as `--retry` does. What is sent with a call that does not end in `/fail` is ignored. An address has the text of 60 failures kept an hour; a failure past that counts and is told of, without its text.

An editor reads it in the check's panel, in the failed result (`response_data`) and, over the [admin API](admin-api.md), in the notification log (`message.job_output`). A viewer does not. Send it as plain text: a compressed one is kept as it came, unreadable.

**It leaves LuxSwirl with the alert**, by email or to a webhook, and is stored unencrypted for as long as raw results are, so keep secrets out of what the job sends. Credentials LuxSwirl recognizes are hidden: a value after a name such as `password`, `token` or `Authorization`, a password in an address, a private key, and tokens of the well-known issuers. Addresses are cut to their host in the alert. It cannot know every form a secret takes (`mysqldump -pSECRET`, "the password is ...", a password with spaces in the middle of a sentence). Whoever has the job's address can write this text, so the alert shows it as the job's words, never in the subject, and an email breaks up the addresses in it (`https[:]//`, `ops[@]example.com`, `example[.]com/path`) so that they are no links. A bare name (`example.com`) stays as it is, and some mail readers link it.

## What it shows

- **Up**: the last call came in time.
- **Down**: no call came by its period and grace ("No call for 26 h, expected every 24 h"), or the job called `/fail`. The next good call brings it up, and sends the recovery.
- **Unknown**: it is disabled, or no call has come and none is late yet since it was made or enabled.

A heartbeat's history, uptime, status page entries and notifications work as any check's. Response times stay empty.

- **After the server was down**, no job is blamed until its whole grace has passed again, since no call could arrive meanwhile. Nor is one missed while it is disabled; once enabled again, it is waited for from then.
- **Changing the period or the grace** never brings it down by itself: the new deadline is at least a whole grace away.
- **It depends on no other check**, cannot be cloned or moved to an agent, and is in no agent's export. A backup of the server carries it, address included.
- **Prometheus** shows it as this page does, and not at all while it is unknown, with `agent="LuxSwirl server"`.

## Keeping the address private

Anyone who has the address can say that the job ran or failed, with a text of their own, and nothing else. A viewer is not shown it, it is stored encrypted, and LuxSwirl hides it in its logs. A proxy in front of the server may log the addresses it serves.

If it leaks, choose **New address** in the check's panel, and put the new one in the job. The old one is refused at once.

## Related

- [Alerts](alerts.md) — who is told, and when
- [Admin API](admin-api.md#heartbeats) and [MCP server](mcp.md) — making and reading heartbeats from scripts and AI assistants
