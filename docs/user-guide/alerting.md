# Alerting

The **Alerting** page, in the sidebar, answers one question: would anybody be told? It says at the top whether alerting is in order, and names each thing that needs a look. Any signed-in user reads it. A [report](reports.md) that is on and was not sent is named there too.

| Section                          | Shows                                                                                                                                                                                                  |
| -------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **Wrong with LuxSwirl itself**   | The problems that go on now, since when, and a button that snoozes one for a day                                                                                                                       |
| **Who is told**                  | Each notification provider: when somebody last received something through it, its last test, and whether its sends fail. Below them, who [knows when LuxSwirl is down](#knowing-that-luxswirl-is-down) |
| **Alerts about LuxSwirl itself** | The alerts below, to make, change and delete                                                                                                                                                           |
| **Not covered**                  | The enabled checks whose outage no alert would tell of, and the alerts that are switched off                                                                                                           |
| **Left so on purpose**           | The checks an alert leaves out by a tag, and the findings somebody accepted, below                                                                                                                     |
| **Held back now**                | The snoozes that hold, and the [maintenance windows](maintenance.md) that are open                                                                                                                     |
| **The last 7 days**              | How many notifications were sent, failed or held, and the checks most were about                                                                                                                       |

An assistant reads the same with the [MCP](mcp.md) tool `alerting_health`, and a script with `GET /api/v1/admin/alerting`.

______________________________________________________________________

## The alerts to start with

A notification provider sends nothing until an alert uses it. The form of a new provider offers the alerts there is none of yet, ticked on an install that has no alert at all; the Alerting page offers them later under **Add the missing alerts**.

| Alert                    | Tells of                                                  |
| ------------------------ | --------------------------------------------------------- |
| **Check down**           | Any check that fails three times in a row, and its return |
| **Agent offline**        | Any agent that sends no heartbeat, and its return         |
| **Check silent**         | Any check whose results stop coming while its agent runs  |
| **Certificate expiring** | Any certificate with 30, 14, 7 and 1 days left            |
| **LuxSwirl itself**      | What is wrong with LuxSwirl, below                        |

They are ordinary alerts, reminded once a day (the certificate one is not): edit or delete them like any other. A dead agent reports no failure, so **Check down** alone says nothing when a whole site goes dark; **Agent offline** does.

______________________________________________________________________

## Leaving something out on purpose

Alerting is in order when nothing needs a look, and what an install chose to leave out needs none.

- **A check an alert leaves out by its own excluded tags** is counted under **Left so on purpose**, not as a finding: give your development sites a tag, and exclude it in the alert's filters. The alert must be on and have a provider that is on, and no other alert that would tell of the outage may cover the check. An alert that leaves out every check there is covers nothing, and they stay a finding.
- **Accept**, beside a finding under **Not covered**, says that it is meant to be so: there is no alert of a kind, or some checks have none. An editor or an admin accepts one. The page then shows it with who accepted it and when, and **Take back** undoes it.

An accepted finding comes back when it gets worse: another check is covered by no alert, or an alert that was made since is deleted again. LuxSwirl looks once a minute, so a change undone within that minute changes nothing. A check that is only switched off for a while stays accepted.

What is broken cannot be accepted: a provider, a job or an agent that fails, an alert that has nobody to tell, or no provider at all. Accepting changes what the page says and nothing else: nobody is told of what was accepted, and the [outside watch](#knowing-that-luxswirl-is-down) is still not called while no alert would tell of an outage.

______________________________________________________________________

## Alerts about LuxSwirl itself

One of these sends one notification when a problem begins and one when it is over, with the reminders you choose between. It tells of what you tick:

| Tick                                   | A problem begins when                                                                                                                                                                                    | It is over                                              |
| -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------- |
| **An agent near a limit**              | For 5 minutes its container holds 80% of the processes or open files it may, or 90% of its memory; or it has over 300 processes of its own, which no agent's checks need                                 | 10 minutes after it is well below (70%, 80% for memory) |
| **An agent losing results**            | The server refused some of its reports for good, or results stamped ahead of time, in the last day                                                                                                       | A day after the last                                    |
| **Results stuck on an agent**          | It is online, and for 15 minutes the reports on its disk have not got fewer from the oldest on. One that drains is no problem                                                                            | 5 minutes after it drains                               |
| **A notification provider that fails** | Its last send failed for good, or one failed three times                                                                                                                                                 | 30 minutes after a send or a test works                 |
| **A scheduler job that fails**         | It failed three times in a row, was switched off for that, or did not run for 20 minutes after it was due. TimescaleDB's own jobs count too: [policies that fail](database-health.md#policies-that-fail) | 30 minutes after it succeeds                            |
| **Alerting that is stuck**             | For 10 minutes the same result waits to be judged, or the same notification to be sent                                                                                                                   | 5 minutes after it moves                                |

Whatever is ticked, such an alert also says once that the key of a [heartbeat group](heartbeats.md#the-same-job-on-many-hosts) made new heartbeats. That is news and no problem: there is no reminder, and no end of it.

- **A provider that fails is told of through the alert's other providers,** so name two where you can. With one, the page is where its failure shows, the outside watch below stops, and the end is told once it works, with how many sends failed.
- **An agent's limits** are read from its container: set `AGENT_PIDS_LIMIT` and `AGENT_MEM_LIMIT` ([agent deployment](../deployment/agent.md)). An agent with none is judged by its number of processes alone. An agent older than the server says less.
- **A snooze** holds one problem, for a day at most, and a **maintenance window** that covers an agent holds that agent's problems. What still goes on afterwards is told then.
- **Making one tells of what goes on already,** within a minute.
- **One that comes and goes is one problem,** told once: each kind has to be gone for the time above. The page says at once that a provider or a job works again.
- **Switching off or deleting what fails is no recovery:** the problem leaves the page, and nobody is told that it is over.

`{{NAME}}` and `{{DETAIL}}` hold the subject and what is wrong in a [custom message](notifications.md#templates-and-variables). The other variables are about checks.

______________________________________________________________________

## Knowing that LuxSwirl is down

No alert of LuxSwirl's own can say that LuxSwirl is down. Something outside must: an agent at another site, an outside watch, or both.

**An agent that watches LuxSwirl** emails you, or calls a webhook, when it cannot reach LuxSwirl for five minutes, or when LuxSwirl says that it cannot send alerts. It names the checks of its own that fail meanwhile. It is set where that agent runs: [Emergency Alerts](emergency-alerts.md). The page lists each such agent, whether it is online, and when its last message, a test included, was sent; one whose last message was not sent needs a look, and so does having such agents with none online.

**Outside watch** calls an address of yours every 5 minutes (**Alerting → Outside watch → Set one up**, for an admin). Whatever listens there tells you when the calls stop:

- a check at [Healthchecks.io](https://healthchecks.io), with its period at the interval and its grace at twice that, or
- a [heartbeat](heartbeats.md) on another LuxSwirl.

A call means "I am running, and could tell you of an outage". None is made while that is untrue, since a call that went out anyway would be false comfort. So it is held back while:

- there is no alert that is on and would tell of a check going down (**Check down**, above, is one) through a provider that is on and works. Set that up first, or the other side soon says that the calls stopped;
- alerts are not being decided or sent, or have waited too long to be;
- the scheduler's passes for silent checks and for LuxSwirl itself do not run;
- the database does not answer.

The page says why a call is held back, and **Call it now** tries the address whatever holds the calls back.

The address is a credential: whoever has it can say that a dead server lives. It is stored encrypted and never shown again, only its host. It is held to the SSRF settings, as a webhook is.

An outside monitor that calls LuxSwirl works too, where it can reach it: point it at `/health/ready`, which answers `503` when the database is down.

______________________________________________________________________

## Knowing that the backup ran

Make a [heartbeat](heartbeats.md) with the period of your backups, and put its address in `.env`:

```
BACKUP_HEARTBEAT_URL=https://luxswirl.example.com/api/v1/ping/luxswirl_hb_...
```

`backup.sh` calls it when a backup is done, and says why when one fails. When no backup is made at all, the call that does not come tells you.

______________________________________________________________________

## Related

- [Alerts](alerts.md): alerts about checks
- [Notifications](notifications.md): providers, the log, and templates
- [Maintenance windows](maintenance.md): holding notifications during planned work
- [Reports](reports.md): how every check did, by email each week or month
- [Limitations](../reference/limitations.md)
