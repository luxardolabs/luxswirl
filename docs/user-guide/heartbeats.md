# Heartbeats

A heartbeat watches a job that LuxSwirl cannot look at: a nightly backup, a cron job, a certificate renewal. The job calls an address of its own when it ends. When no call comes in time, the check goes down, and its alerts say so. A job that also says when it starts, how it ended and what it printed is [timed, judged and quoted](#runs), and [one key](#the-same-job-on-many-hosts) does for the same job on many hosts.

**Access:** **Status** in the sidebar, then **New Heartbeat**. Making and changing one takes an editor.

______________________________________________________________________

## Setting one up

1. Choose **New Heartbeat**. Say when the job runs, best by the line that starts it, and how late it may be. The rest can stay as it is.
1. Copy the command it shows, and add it to the end of the job.
1. Run the job once. The check goes from unknown to up.

| Field                                     | Default        | Notes                                                                                                     |
| ----------------------------------------- | -------------- | --------------------------------------------------------------------------------------------------------- |
| **Name**                                  | —              | One of a kind among heartbeats                                                                            |
| **When the job runs**                     | Every so often | Or by its cron line, or by its systemd timer: [Schedules](#schedules)                                     |
| **Runs every**                            | 1 day          | 1 minute to 31 days, counted from the last call                                                           |
| **Time zone**                             | The server's   | With a schedule: the one of the machine the job runs on                                                   |
| **May be late by**                        | 1 hour         | 1 minute to 7 days. Longer than the time the job takes varies by, or a slow night looks like a missed one |
| **One run may take**                      | No limit       | 1 minute to 7 days. For a job that [says when it starts](#runs): past it the check is down                |
| **Unusual runs are failures**             | Off            | See [Runs](#runs)                                                                                         |
| **Its text must have**, **must not have** | —              | Up to 10 keywords each, one a line. See [Judge a run by its text](#judge-a-run-by-its-text)               |
| **Tags**, **Description**                 | —              | As any check's                                                                                            |
| **Depends On**                            | None           | A check of the host the job runs on: see [below](#when-the-jobs-host-is-down)                             |

An alert that covers every check covers a heartbeat too. Put any other on it when you make the alert, in **Settings → Alerts**. A missed call is stored as a failure, so a **Status Change** alert tells of it and a **No Data** one does not. It is told at the first missed call or failed run, whatever number of failures in a row the alert waits for: the grace is what a late call is allowed. The alert's resend interval says how often an outage is told again while it lasts; a heartbeat has no resend setting of its own.

## Schedules

Give a job that cron or a systemd timer starts the same line it has there. The next deadline is then the schedule's next time plus the grace, whenever the job calls: a nightly job run by hand at noon is still expected that night. With **Every so often** it would be expected at noon the day after.

The form shows the next five times as you type, by the clock of the time zone. Compare them with what the job's machine says (`systemctl list-timers`, for one) before you save.

| The job's                 | Example                       | Read as                                                                                        |
| ------------------------- | ----------------------------- | ---------------------------------------------------------------------------------------------- |
| **cron line**             | `0 2 * * *`                   | The five fields before the command, as Debian's cron reads them                                |
|                           | `@daily`                      | `@hourly`, `@daily`, `@midnight`, `@weekly`, `@monthly`, `@yearly`, `@annually`; not `@reboot` |
|                           | `0 0 13 * 5`                  | The 13th **or** a Friday: cron takes either when both are given                                |
| **timer's `OnCalendar=`** | `Mon..Fri 02:00`              | As `systemd.time(7)` has it                                                                    |
|                           | `Fri *-*-13`                  | A Friday the 13th: systemd takes **both**                                                      |
|                           | `*-*~1 23:00`                 | The last day of each month                                                                     |
|                           | `*:0/15`                      | Every 15 minutes. A time always has its hours: `*/15` alone is no systemd line                 |
|                           | `daily`, `weekly`, `monthly`  | And the other names systemd has                                                                |
|                           | `*-*-* 02:00:00 Europe/Paris` | A time zone in the line counts for that line                                                   |

A timer with several `OnCalendar=` lines is one schedule: put each on a line of its own, at most 10. Fractions of a second and Unix times (`@1798700000`) are not read. A schedule that never comes again, or comes more than once a minute, is refused.

**The time zone** is the one of the machine the job runs on. `timedatectl` says it there; in a container it is most often `UTC`. Cron and systemd both go by it, so LuxSwirl does, through every clock change:

| The night the clocks change     | cron                       | systemd                              |
| ------------------------------- | -------------------------- | ------------------------------------ |
| The job's time is skipped       | It runs as the clock moves | It does not run                      |
| The job's time comes twice      | It runs the first time     | It runs the first time               |
| Several runs an hour, or hourly | They go on through both    | The second of the two hours has none |

**What belongs in the grace:**

- The time the job takes, since it calls when it ends.
- A timer's `RandomizedDelaySec=` and `AccuracySec=`: a run may start that much later than its line says.
- A machine that is off at night. A timer with `Persistent=true` runs what it missed once the machine is back, so its call comes late: give it a grace that long, or expect to be told.

**A call is due when the job starts**, by the schedule, and not one period after the last call, which is about when the job ends. So for a heartbeat that depends on a check of its host, a host that went down at any moment while the job ran holds the missed call, however long the job is.

**A timer that counts from its last run** (`OnUnitActiveSec=`, `OnUnitInactiveSec=`) has no times of its own: that is **Every so often**.

A call up to 5 seconds before a time of the schedule counts as the one for it, since two clocks never quite agree. An earlier one does not.

### Proxmox Backup Server

Its job schedules are calendar lines too, and each one works here as a systemd line: `daily`, `mon..fri 02:00`, `sat *-1..7 15:00`, `*:0/30`, `8..17,22:0/15`. They have no time zone and go by the server's own, so set that in the form. What this guide says of `~` and of a repeated range (`1..20/5`) works for a systemd timer and not in Proxmox Backup Server.

## Calling it

Send a `POST` to the address when the job ends well, and to the address with `/fail` after it when it does not. That is all a heartbeat needs; the rest says more.

| Address                   | Says                                                                      |
| ------------------------- | ------------------------------------------------------------------------- |
| `<address>`               | The job ended well                                                        |
| `<address>/fail`          | It failed: the check is down at once                                      |
| `<address>/<exit status>` | It ended with that status, 0 to 255: 0 is a good end, any other a failure |
| `<address>/start`         | It begins. No success: the check stays as it is until the job ends        |
| `<address>/log`           | A note, kept with the calls. It changes nothing                           |

Each takes text as its body, and `?rid=<uuid>`, an id for a run whose start and end are to be told apart from another's.

**cron**

```bash
0 2 * * * /opt/backup.sh && curl -fsS -m 10 --retry 5 -X POST https://luxswirl.example.com/api/v1/ping/<token>
```

**A script that also says when it starts, and reports its failures at once**

```bash
#!/bin/sh
address=https://luxswirl.example.com/api/v1/ping/<token>
curl -fsS -m 10 --retry 5 -X POST "$address/start"
/opt/backup.sh
curl -fsS -m 10 --retry 5 -X POST "$address/$?"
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
| `422`  | The exit status is over 255, or the `rid` is no UUID                                                                         |
| `405`  | The call was not a `POST`. Opening the address in a browser does nothing, so a chat's link preview never says that a job ran |
| `429`  | More than 30 calls in a minute                                                                                               |
| `503`  | The call was not taken, for one because its check is being changed: send it again, as `curl --retry` does                    |

### Runs

A job that calls `/start` as it begins has its runs timed. The check's panel shows how long each took, as a list and as a chart, and "Running since" while one goes on: such a job is not [late](#what-it-shows), however long it takes within its grace.

- **A run that hangs:** set **One run may take**, and a run past it brings the check down, once: "The job started at 02:00 GMT and has not finished, over its limit of 2 h". Its end, when it comes, brings the check up again. The limit can be longer than the grace: a run that began in time is waited for until its limit, unless another run has ended since. Without one, a run that hangs is told of when its call is missed.
- **Alerts say which:** "The job never started: no call for 26 h, expected at 2027-01-05 02:00 Europe/London", "The job started at 02:00 GMT and has not finished" or "The job failed after 14 min, with exit status 1".
- **A run unlike the others:** one that took at least twice as long as the job's runs usually do, or at most half as long, and differs by at least 10 seconds, is marked in the panel. With **Unusual runs are failures** on, it is a failure too: a backup that ends in 3 seconds is a broken one. What is usual is the mean of its last 7 good runs, once there are 5, so a job that changed for good is usual again within about a week of runs.
- **Runs that overlap:** give each an id, the same on its start and its end: `rid=$(uuidgen)`, then `"$address/start?rid=$rid"` and `"$address/$??rid=$rid"` (the shell reads the first `?` as part of `$?`). Without one the last start counts, and a run whose end never came is kept as "No end heard".
- **Its run time is no response time:** a latency alert does not read it. It is in each result's `metrics.heartbeat.run_seconds` and in Prometheus.

### Judge a run by its text

A job can end well and still have done nothing. **Its text must have** and **must not have** take keywords, read in what the job sends with a good call: without one it must have, or with one it must not, the call is a failure, and the alert says which rule ("The job's text has "ERROR""). Upper and lower case differ. Only the last 4 KB are read, as they are kept, so a keyword belongs at the end of the log. A good call that sends no text breaks every "must have". A start and a note are not judged.

### Send its log

Send the job's log with the call that ends it. It is kept, and the alert of a failure carries the end of it:

```bash
#!/bin/sh
address=https://luxswirl.example.com/api/v1/ping/<token>
/opt/backup.sh > /tmp/backup.log 2>&1
status=$?
tail -n 50 /tmp/backup.log | curl -fsS -m 10 --retry 5 --data-binary @- "$address/$status"
```

The last 4 KB are kept, from the start of a line where it can be, as plain text: colors and control characters are dropped. Cut a log by its lines, as `tail -n` does, never by its bytes (`tail -c`): half a password is not recognized as one. A short log needs no `tail`, but a web server in front refuses a body over its limit (10 MB with the nginx LuxSwirl ships), and the call with it. A web server in front also waits for the whole of it, so a call cut off halfway is heard only if it is sent again, as `--retry` does. An address has the text of 60 failures kept an hour, and of 60 other calls; one past that counts and is told of, without its text.

**Every call is kept**, the newest 1,000 of a heartbeat, with when it came, what it said, the address it came from and what the client called itself; and the text of the newest, up to 1 MB together. An editor reads all of it in the check's panel, over the [admin API](admin-api.md#heartbeats) and from an AI assistant. A viewer reads when each call came and what it meant, and none of the rest.

A failure's text is also in the failed result (`response_data`) and, over the [admin API](admin-api.md), in the notification log (`message.job_output`). Send it as plain text: a compressed one is kept as it came, unreadable.

**It leaves LuxSwirl with the alert**, by email or to a webhook, and is stored unencrypted, that of a failure for as long as raw results are, so keep secrets out of what the job sends. Credentials LuxSwirl recognizes are hidden: a value after a name such as `password`, `token` or `Authorization`, a password in an address, a private key, and tokens of the well-known issuers. Addresses are cut to their host in the alert. It cannot know every form a secret takes (`mysqldump -pSECRET`, "the password is ...", a password with spaces in the middle of a sentence). Whoever has the job's address can write this text, so the alert shows it as the job's words, never in the subject, and an email breaks up the addresses in it (`https[:]//`, `ops[@]example.com`, `example[.]com/path`) so that they are no links. A bare name (`example.com`) stays as it is, and some mail readers link it.

## The same job on many hosts

A backup that runs on 30 hosts needs 30 heartbeats, and no address of its own in each host's script. Make a **group**: it has one key, and each host's job calls that key with a name of its own.

1. Open **Status → Heartbeat Groups → New Group**. Say what a new heartbeat starts with: any setting of [the table above](#setting-one-up), its schedule for one.
1. Copy the command it shows, and put the same line on every host.
1. Each host's heartbeat is made by its job's first call, and shows in the group.

```bash
0 2 * * * /opt/backup.sh && curl -fsS -m 10 --retry 5 -X POST "https://luxswirl.example.com/api/v1/ping/<key>/$(hostname)?create=1"
```

To be told of a failure at once, send the job's exit status after the name. Keep it first: `$(hostname)` sets `$?` anew, so a failure written as `$(hostname)/$?` can reach LuxSwirl as `0`, a success.

```bash
/opt/backup.sh; ended=$?
curl -fsS -m 10 --retry 5 -X POST "https://luxswirl.example.com/api/v1/ping/<key>/$(hostname)/$ended?create=1"
```

| Address                                        | Says                                                    |
| ---------------------------------------------- | ------------------------------------------------------- |
| `<key>/<name>`                                 | The job ended well                                      |
| `<key>/<name>/fail`, `<key>/<name>/<1 to 255>` | It failed. `/0` is a good end                           |
| `<key>/<name>/start`, `<key>/<name>/log`       | It began, or has something to note. Neither says it ran |

- **`?create=1`** makes the heartbeat when the group has none of this name. Without it such a call is a `404`, so a job whose name must be there already leaves it out.
- **A call can say what the new heartbeat starts with**, in place of the group's defaults, as in the table below. It changes nothing of one that is made already, so the line can stay as it is.
- **A name is one of a kind among all heartbeats.** One that a heartbeat outside the group has is refused (`409`). With two groups on the same hosts, put the job in the name: `$(hostname)-backup` and `$(hostname)-updates`.
- **`start`, `fail`, `log` and a bare number are no names** (`422`): that is what an empty `$(hostname)` or a forgotten name looks like.
- **A renamed heartbeat is still called by the name its job uses.** The group shows both.
- **What every host needs can be set once**: the group's **Depends On** is what each new heartbeat depends on, a router or the backup server. When that check is deleted, new heartbeats depend on none, the group's page says so, and no job's call fails for it.
- **Changing the group's defaults** changes the next heartbeats, not those it has.

| In the call                                    | Means                                                                                           |
| ---------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| `period_seconds=604800`                        | It runs every so often                                                                          |
| `cron=0+2+*+*+*`, `on_calendar=Mon..Fri+02:00` | It runs by this line, one of the two; `+` stands for a space                                    |
| `time_zone=Europe/Paris`                       | The clock of that line, or, alone, of the group's own schedule: for a host in another time zone |
| `grace_seconds=7200`, `max_run_seconds=3600`   | How late it may be, and how long one run may take                                               |
| `tags=nas,weekly`                              | Which of the group's own tags it gets, in place of all of them                                  |

`curl -G` would send a `GET`: with a line to escape, use `--url-query` (curl 7.87 on), `curl -fsS -X POST --url-query create=1 --url-query "cron=0 2 * * *" "https://luxswirl.example.com/api/v1/ping/<key>/$(hostname)"`.

**A new heartbeat is told of once**, by the alerts [about LuxSwirl itself](alerting.md#alerts-about-luxswirl-itself): a mistyped hostname makes one as a real one does. Delete one that is no job of yours, or it goes down when its next call does not come. Those of one minute come in one notification.

### What the key can do

It calls the heartbeats of its group and makes new ones, and nothing else: it reads, changes and deletes none, and reaches none outside the group. Whoever has it can say that any job of the group ran or failed, and can fill the group with made-up names. The group's limit (100 heartbeats, or what you set, up to 1,000) ends that: past it a first call is a `409` that says so, and the jobs it has are heard as before. One key takes 1,200 calls a minute, and one name 30.

An editor reads the key in the group's panel; a viewer does not. It is stored encrypted and hidden in the logs, as a heartbeat's own address is.

| In the group's panel | What it brings                                                                                                                       |
| -------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| **New key**          | The old key is refused at once. Every job of the group needs the new one before its next run, or its heartbeat goes down             |
| **Revoke**           | The key is refused, with none in its place. **Every heartbeat of the group goes down** as its next call is missed                    |
| **Delete group**     | The key is refused. The heartbeats stay, with their history, each at an address of its own, which its panel shows: put it in the job |

A heartbeat made by a group is changed, disabled and deleted as any other. While its job still calls with `?create=1`, one that was deleted is made again.

## What it shows

- **Up**: the last call came in time.
- **Late**: up, but its call is due, still within its grace, and no run is going on. It is drawn in amber, as a degraded check is, and changes nothing else: its uptime, its outages and its alerts go on as for a check that is up.
- **Down**: no call came by its period and grace ("No call for 26 h, expected every 24 h"), or by its schedule's time and grace ("No call for 25 h, expected at 2027-01-05 02:00 Europe/London"), the job said that it failed, or a run broke a rule of its own: its time limit, a keyword, an unusual time. The next good call brings it up, and sends the recovery.
- **Unknown**: it is disabled, or no call has come and none is late yet since it was made or enabled.

A heartbeat's history, uptime, status page entries and notifications work as any check's. Response times stay empty.

- **After the server was down**, no job is blamed until its whole grace has passed again, since no call could arrive meanwhile. A run that began before it went down is held to no time limit, since its end may have been lost, and is not judged unusual. Nor is one missed while it is disabled; once enabled again, it is waited for from then.
- **Changing the period, the grace or the time limit** never brings it down by itself: the new deadline is at least a whole grace away. A changed schedule is waited for from its next time on; a new grace with a schedule counts for the run already waited for, so one overdue by it is said within a minute.
- **While it stays down**, one failure is stored for each period, or for each time of its schedule.
- **A schedule whose last time has passed** (`2027-01-05 10:00`) expects no more calls, and the panel says so.
- **No check can depend on it.** It cannot be cloned or moved to an agent, and is in no agent's export. The [admin API](admin-api.md#heartbeats) and the MCP tool `export_heartbeat` hand out its settings, to make the same one elsewhere with an address of its own; the check it depends on is named by its id, which is another on another server. A backup of the server carries it, address included.
- **Prometheus** shows it as this page does, and not at all while it is unknown, with `agent="LuxSwirl server"`. `luxswirl_heartbeat_run_seconds` is how long the last run took of a job that says when it starts.

## When the job's host is down

A host that is down runs none of its jobs, and each of them would say so. Set **Depends On** to a check that watches the host, such as its ping, and the host's own alert is the only one.

- **What is held:** a missed call, when that check, or any check above it, was down at any moment from when the call was due to when it was missed. A nightly job due at 02:00 with an hour's grace is held when its host was down at 02:00 and back at 02:20: the run it slept through does not come later.
- **What is told:** the next missed call, if the host was up all that time. So is a missed call whose host was up when it was due, however long it was down earlier in the day.
- **`/fail` is told at once**, whatever is down: the job itself said that it failed. So is a run that began and has not finished: its host let it start.
- **While held** the heartbeat is still **Down**. The notification log has it as `suppressed` ("Suppressed: parent check '\<name>' was down when the call was due"), and an AI assistant's `explain_alerts` names the check. The job's next good call brings it up, and no recovery is sent, as nobody was told that it was down.
- **A host that keeps going down** does not hide a job for ever: of calls missed in a row with the host back up in between, the first three are held and the fourth is told.
- **A long job:** the call is due one period after the last one, when the job usually ends. If the host went down and came back while the job ran, before that, the missed call is told. Give such a job its [schedule](#schedules): the call is then due when the job starts.
- **Deleting the check** moves the heartbeat up to what that check depended on, as any [dependent check](checks.md#depends-on-alert-dependency). If nothing is left above it, a missed call held until then is told.

## Keeping the address private

Anyone who has the address can say that the job ran or failed, with a text of their own, and nothing else. A viewer is not shown it, it is stored encrypted, and LuxSwirl hides it in its logs. A proxy in front of the server may log the addresses it serves.

If it leaks, choose **New address** in the check's panel, and put the new one in the job. The old one is refused at once.

## Related

- [Alerts](alerts.md) — who is told, and when
- [Alerting](alerting.md) — whether anybody would be told, and the alerts about LuxSwirl itself
- [Admin API](admin-api.md#heartbeats) and [MCP server](mcp.md) — making and reading heartbeats from scripts and AI assistants
