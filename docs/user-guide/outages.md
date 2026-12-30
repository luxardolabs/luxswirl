# Outages

An outage is a check's failing results in a row, from the first failure to the next success. The checks that several agents run count as one: their failures that overlap are one outage. Any other check runs in one place at a time, so a success at any agent ends its outage, and one that goes on through a move to another agent is one. If several agents ran it then and one does now, the successes of an agent that ran it in turn with another end nothing for that other. LuxSwirl works outages out from the results each time it is asked, so there is nothing to open or close.

**Access:** **Outages** in the sidebar, for everyone signed in.

The page lists the outages of the last 24 hours, 3 days or 7 days: those going on first, then the newest. Each has when it began, how long it lasted, its error, and whether anybody was notified of it. Choose a check's name to open its details. The list renews itself every minute and holds the newest 200. It is at most 15 seconds older than the results.

An outage that began before the days listed is shown with its own start, the same in every list. That is looked for as far back as results are kept; for a check that several agents run, in the last 14 days, and further back unless very many failed. Then the notifications sent before the oldest result kept say since when it is known. One is not counted when the check has come back since: another of its outages ended later, or a recovery was sent after it and no result shows this outage going on through that.

**When a start is known.** A start is known when what came before it is: a success that would have ended it (for a check that several agents run, of the agent the outage began at; for any other, at any agent but one that ran it in turn with the failing one), or nothing at all, because the check or that agent was added after the oldest result kept, or had not run for 40 days. Every list goes by that, however many days it shows. Where a start is not known, the page says **Before** the oldest time known, and that it lasted **More than** the time since.

When the database is too slow to read everything in time, the page still opens: it lists what it could read, and says that there may be more.

| State     | Means                                                        |
| --------- | ------------------------------------------------------------ |
| Down now  | The check is failing                                         |
| Over      | It passed again, or the agent that found it down was retired |
| Not known | Nothing has reported since it failed, so nobody can say      |

______________________________________________________________________

## "I'm on it"

Choose **I'm on it** beside an outage that goes on, and everybody who opens the page sees your name and since when. Anyone signed in may, as anyone may snooze an alert. The first one to say so stays; **Nobody is** takes it back, whoever said it. A page drawn before that outage ended changes nothing: it says that the outage is over.

- **It is said of that outage alone.** Once the check has passed, the name stays with the outage in the list, and the check's next outage is nobody's until somebody takes it. Every list says so, also of an outage whose start is not known.
- **Once said, it is stored.** When the database fails, or is too slow, as the list is read again after it, the page says so and keeps the list it has for up to a minute.
- **It lasts as long as the outage does.** Results are dropped after the days set under **Settings**, and the name stays on an outage that goes on for longer, unless a later result shows that the check came back.
- **It holds nothing back.** Reminders and the recovery are sent as they would be. To stop them for a while, [snooze the alert](alerts.md#snooze) or open a [maintenance window](maintenance.md).

An assistant does the same with `acknowledge_outage` and `withdraw_outage_acknowledgement`, and `what_happened` says who is on each outage.

______________________________________________________________________

## Outages that repeat on a schedule

A check that fails at the same time every night points at a cron job, a backup or an automatic update. `recurring_outages`, for an [AI assistant](mcp.md) or on the [admin API](admin-api.md#insights), names such checks:

> `nas-web` fails every 12 h at 06:11 and 18:11 UTC, for about 4 minutes; 14 times in 7 days, and once it did not.

It reads the outages of the last 7 days, or of as many as you ask for, up to 31.

**What counts as a schedule**

| Rule              | What it means                                                                                                                                                                                                                                                                                                                                                |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Enough repeats    | At least 4 outages at one time of the period, each in a period of its own. Two outages a day apart, or three, are not named                                                                                                                                                                                                                                  |
| Close to the time | They begin within the check's own interval of each other, plus 2 minutes for a period of a few hours and up to 10 minutes for a day or longer. A check that runs every 5 minutes notices a failure that much later                                                                                                                                           |
| Still going on    | Since the first one, at most 3 periods in 10 passed without it. Of a daily one that never came on a Saturday or a Sunday, only the working days are counted (`missed` still counts its weekends). One that stopped soon does not count                                                                                                                       |
| Not chance        | So many at one time would come to fewer than one in two thousand checks that fail as often at any of their runs. How often a check fails is taken from the hours around that time where it fails more in those, so one that flaps at night or in office hours alone is not named either. One that also fails now and then is, with `other_outages` beside it |

The periods looked for are 1, 2, 3, 4, 6, 8, 12 and 24 hours and a week, with up to six times in each, and then the outages' own usual gap when it is an hour or more, such as every 5 hours. A weekly schedule needs four weeks: ask for 31 days. So does one of a check that runs once an hour or less often: a week holds too few of its runs to tell a schedule with a miss or two from chance. Many other outages within about three hours of the time hide a schedule, a weekly one above all, since the two then look alike. The other way round, a check that flaps within the same three hours or less of each day may be named: its outages do begin at about one time.

A monthly schedule is not found, nor is a period under an hour, or one shorter than about eight times the check's interval.

**Whose clock.** Times are told by the time zone asked for (`time_zone`), else by the one set under **Settings**, and each answer names it. That clock is followed through a change to or from daylight saving time, so a job that runs at 02:30 local time stays one schedule. One that only UTC's clock keeps is told in UTC. A gap no clock keeps, such as every 5 hours, has no times of day.

Only enabled checks are named, and an outage that was already going on when the days began is left out, since its start is not known.

`since` in the answer is later than the days asked for when there were more outages than one answer is made from, or when they could not all be read or judged in time: a schedule from before then may be missing.

______________________________________________________________________

## What failed with this error?

`search_failed_results` finds failed results across every check, by any of:

| Field            | Finds                                                                          |
| ---------------- | ------------------------------------------------------------------------------ |
| `error_kind`     | One kind of failure, such as `tls_error` or `connection_refused`               |
| `error_type`     | The broad category, such as `connection_error`                                 |
| `http_status`    | One status code, such as `503`                                                 |
| `error_contains` | Text in the error, whatever its case                                           |
| `hours`          | How far back: 24 unless you say, 168 (a week) at most                          |
| Check filters    | `agent_id`, `check_type`, `tag` and `search`, as the list of checks takes them |

It answers by check, the one that failed last first: how many results match, the first, the last, and the newest one's error. *Every certificate error this week* is `error_kind: tls_error` with `hours: 168`.

**What a viewer finds.** A viewer is shown most errors as their kind in words, such as *TLS handshake failed*, and `error_contains` searches that text for them, never the stored one: a search finds nothing by what it may not show. An editor's searches the errors whole.

A viewer's text search reads at most 20,000 different errors, of 4 million characters together. When there are more it reads the newest, and `since` says from when.

______________________________________________________________________

## An uptime report

`uptime_report` gives uptime, the number of outages, the total downtime and the five worst checks for each tag, status page or check, over 7, 30 or 90 days, the lowest uptime first. One call makes a monthly report for each customer, with a tag such as `customer:acme` on their checks and `prefix: customer:`.

| Figure             | How it is counted                                                                                                                                                            |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `uptime_percent`   | Of a check's results, those that passed, as on a status page. A group's is the mean of its checks', so one that runs every 10 seconds weighs no more than another            |
| `outages`          | The outages of its checks, added up                                                                                                                                          |
| `downtime_seconds` | How long those lasted, added up: two checks down for the same hour are two hours. One that goes on counts until now, and one from before the days asked for from their start |

A check with two tags counts in both. A status page's checks are those it shows now. A check with no result in the time has no uptime and is not counted as up or down.

**How far back outages are known.** Uptime is kept by the hour for a year (at least 90 days, whatever you set). Outages are read from the results themselves, which are kept for the days set under **Settings** and dropped after. `outages_known_since` says since when outages and downtime are counted: with results kept for 30 days, a 90-day report has 90 days of uptime and the outages of the last 30. It is also later when there were more failures than a report reads (about 20,000 outages), or could read in time; then those that had not ended by that time are counted, and their downtime from it.

______________________________________________________________________

## See also

- [Alerts](alerts.md): being told of an outage
- [Admin API](admin-api.md#insights) and [AI assistants](mcp.md): the calls that read outages
- [Maintenance windows](maintenance.md): planned work, whose outages are not notified
- [Reports](reports.md): uptime and outages of each check by email, each week or month
