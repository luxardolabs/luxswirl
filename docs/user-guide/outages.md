# Outages

An outage is a check's failing results in a row, from the first failure to the next success. The checks that several agents run count as one: their failures that overlap are one outage. LuxSwirl works outages out from the results each time it is asked, so there is nothing to open or close.

______________________________________________________________________

## Outages that repeat on a schedule

A check that fails at the same time every night points at a cron job, a backup or an automatic update. `recurring_outages`, for an [AI assistant](mcp.md) or on the [admin API](admin-api.md#insights), names such checks:

> `nas-web` fails every 12 h at 06:11 and 18:11 UTC, for about 4 minutes; 14 times in 7 days, and once it did not.

It reads the outages of the last 7 days, or of as many as you ask for, up to 31.

**What counts as a schedule**

| Rule              | What it means                                                                                                                                                                                                      |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Enough repeats    | At least 4 outages at one time of the period, each in a period of its own. Two outages a day apart, or three, are not named                                                                                        |
| Close to the time | They begin within the check's own interval of each other, plus 2 minutes for a period of a few hours and up to 10 minutes for a day or longer. A check that runs every 5 minutes notices a failure that much later |
| Still going on    | Since the first one, at most 3 periods in 10 passed without it. A job of the working days counts as daily; one that stopped soon does not count                                                                    |
| Not chance        | So many at one time would come to fewer than one in ten thousand checks that fail as often at any time. A flapping check is not named; one that also fails now and then is, with `other_outages` beside it         |

The periods looked for are 1, 2, 3, 4, 6, 8, 12 and 24 hours and a week, with up to six times in each, and then the outages' own usual gap when it is an hour or more, such as every 5 hours. A weekly schedule needs four weeks: ask for 31 days. A monthly one is not found, nor is a period under an hour, or one shorter than about eight times the check's interval.

**Whose clock.** Times are told by the time zone asked for (`time_zone`), else by the one set under **Settings**, and each answer names it. That clock is followed through a change to or from daylight saving time, so a job that runs at 02:30 local time stays one schedule. One that only UTC's clock keeps is told in UTC. A gap no clock keeps, such as every 5 hours, has no times of day.

Only enabled checks are named, and an outage that was already going on when the days began is left out, since its start is not known.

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

A viewer's text search reads at most 20,000 different errors. When there are more it reads the newest, and `since` says from when.

______________________________________________________________________

## See also

- [Alerts](alerts.md): being told of an outage
- [Admin API](admin-api.md#insights) and [AI assistants](mcp.md): the calls that read outages
- [Maintenance windows](maintenance.md): planned work, whose outages are not notified
