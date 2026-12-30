# Reports

A report goes out by email each week or month: what needs a person, then how every check and [job](heartbeats.md) stands and how it did. It comes in a quiet week too, so one that does not come is itself a sign.

**Access:** **Reports** in the sidebar. Everyone signed in can read the page and what a report says; making, changing, sending and deleting one take an editor.

______________________________________________________________________

## Setting one up

A report goes out through an [email provider](notifications.md), to that provider's recipients. To send it to somebody else, make an email provider with their address: it needs no alert.

1. Choose **New Report**, name it, and choose the provider.
1. Save it. It is off.
1. Choose **Preview** to read what it would say now, and **Send now** to send it once.
1. Edit it, and tick **Send it by itself**.

| Field                 | Notes                                                                                                                                                          |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **How often**         | Each week on a day, or each month on a day of the month. In a month that is shorter it goes out on the last day                                                |
| **At**, **Time zone** | The hour is read in the time zone, and the times in the report are written in it                                                                               |
| **About**             | Every check, the checks with one of some tags (or whose agent has one), or the checks a [status page](status-pages.md) shows. It is worked out for each report |
| **Send it by itself** | Left off, it goes out only when somebody chooses **Send now**                                                                                                  |

There can be 50 reports, each about something else or for somebody else.

______________________________________________________________________

## What it says

On top, under **Needs a look**:

| Heading                  | Lists                                                                                                                         |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------------------- |
| **Down now**             | Each check that is down, since when, and with what error                                                                      |
| **Never reported**       | A check with no result, or a job with no call, since it was made                                                              |
| **Silent**               | A check whose results stopped coming                                                                                          |
| **Left out of alerting** | A check whose outage no alert would tell anybody of, unless that was [accepted](alerting.md#leaving-something-out-on-purpose) |

Each names 25 checks at most, and says how many more there are. Then comes every check, the worst first, with its state, uptime, outages and time down, and the same for as long before. It lists 100, and says how many it leaves out.

The figures are those of the pages: uptime and outages are the [uptime report's](outages.md#an-uptime-report), and the state is the dashboard's. A weekly report is about the 7 days before it, and a monthly one goes back to the day the last was due. A preview, or one sent by hand, is about the last 7 or 30 days. Where results are no longer kept that far back, the report says since when it counts outages.

Nobody knows who reads a mail, so it says only what a viewer may read: an error without credentials, no address of a target past its host, nothing of what a browser check's script wrote. The mail holds the same as text and as HTML, and loads no picture or anything else from outside.

______________________________________________________________________

## When it does not arrive

A report is made once for each time it is due. When the server is down at that hour, it goes out once the server is back; after several weeks down, one goes out and not several. A clock change sends neither two nor none.

It is sent as a notification is: up to five attempts within about 45 minutes, all of them the same mail to a mail reader. The provider's rate limit does not hold it, and it does not count towards that limit.

A report that is on and was not sent is named on the [Alerting page](alerting.md), and so is one whose provider was switched off or deleted. **Send now** sends another; once one arrives, the page is in order again. **Read it** shows the last one made, whether it arrived or not. The newest 26 of each are kept.

______________________________________________________________________

## For scripts and AI assistants

The [admin API](admin-api.md#summary-reports) and the [MCP server](mcp.md) do all of it: list, make, change, preview, send, and read the last one.

______________________________________________________________________

## Related

- [Outages](outages.md): what happened, and the uptime report for any 7, 30 or 90 days
- [Alerting](alerting.md): whether anybody would be told
- [Notifications](notifications.md): email providers
