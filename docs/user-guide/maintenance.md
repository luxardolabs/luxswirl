# Maintenance windows

A maintenance window keeps planned work quiet. While it is open, notifications about what it covers are held. Results, history and uptime are recorded as ever.

**Access:** **Maintenance** in the sidebar. Everyone signed in can read it; making, changing, ending and deleting a window take an editor.

______________________________________________________________________

## Example: a patch night

Thirty hypervisors are patched on Thursday night and reboot one after another. Each runs an agent tagged `hypervisor`.

1. Choose **New Window** and name it *Hypervisor patching*.
1. Set **Starts** to Thursday 22:00 and **Ends** to Friday 02:00.
1. Tick the tag `hypervisor`, and save. The message says how much it covers: *It covers 214 checks, 30 agents*.

| When        | What happens                                                | What is sent                                                    |
| ----------- | ----------------------------------------------------------- | --------------------------------------------------------------- |
| 22:10–01:30 | Hosts reboot; their checks fail and their agents go offline | Nothing                                                         |
| 01:40       | `hv-17` does not come back                                  | Nothing yet                                                     |
| 02:00       | The window closes                                           | Within about a minute: `hv-17` is down, and its agent is silent |
| 02:15       | `hv-17` is fixed                                            | Its recovery                                                    |

If the work is done at 01:00, choose **End now**.

______________________________________________________________________

## Setting one up

| Field                                                      | Notes                                                                                   |
| ---------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| **Name**                                                   | Shown wherever a notification it held is listed, as *maintenance: \<name>*              |
| **Once**: **Starts**, **Ends**                             | At most 31 days. Left empty, **Starts** is the moment it is saved                       |
| **Every week**: **Days**, **Opens at**, **Stays open for** | It opens on each of the days, and may run past midnight. At most 7 days                 |
| **Time zone**                                              | The times are read in it                                                                |
| **Tags**                                                   | Every check with one of them, and every agent with one of them                          |
| **Agents**                                                 | Each agent, and every check it runs                                                     |
| **Checks**                                                 | Just these                                                                              |
| **Also cover the checks that depend on these**             | Everything below a covered check, all the way down a chain of [dependencies](checks.md) |
| **Announce it on status pages**                            | See [On status pages](#on-status-pages)                                                 |

What a window covers is worked out as it is needed, so a host tagged during the window is covered from then on. The list says how much each window covers now; *Nothing* means that no check or agent has the tag.

**Clock changes.** A weekly window opens at the same time by the wall clock all year. It stays open for the time it says, so on the night the clocks change it closes an hour earlier or later by the wall clock. A window set to open in the hour that a change skips opens an hour later that night.

**A check that several agents run** is covered whole when the check is, or when all of those agents are. When only some are, the failures they report are held and the others' are sent. While a covered agent still sees the check failing, no recovery is sent.

______________________________________________________________________

## What is held, and what is sent after

| What happens                                                          | What is sent                                                                 |
| --------------------------------------------------------------------- | ---------------------------------------------------------------------------- |
| An outage begins and ends inside the window                           | Nothing                                                                      |
| An outage is still going on when it closes                            | One notification, within about a minute, without waiting for the next result |
| An outage sent before the window ends inside it                       | Its recovery, after the window                                               |
| That one ends inside it, and another is going on                      | The recovery of the first, then the new outage                               |
| A notification was decided before it opened, and is not delivered yet | It waits. After the window it is sent if it is still true                    |
| Reminders of an outage                                                | None inside the window; they go on after it                                  |

What still goes on is sent within about a minute of the end (a check gone silent, about two), once the results measured inside the window are in. An agent that reports less often than every 10 seconds is given that much longer, and one that is cut off when the window closes is waited for up to 5 minutes, since it may have seen the end of an outage. A check moved to another agent or changed meanwhile is judged on its first result since. One switched off, or whose agent was paused, disabled or archived, sends nothing until it runs again: then it is judged with what happened inside the window.

The same goes for every kind of alert: slow answers, expiring certificates, checks that stopped reporting and agents gone offline. A [heartbeat](heartbeats.md) is covered as any check is.

- **Windows that overlap** hold until the last of them closes.
- **A window changed, ended or deleted while it is open** counts as closed for what it no longer covers.
- **End now** closes a weekly window until its next day, even when its times are changed meanwhile. An edit form opened before a window was ended or changed saves nothing, so it cannot open the window again.
- **A check that depends on a covered one** stays quiet while that one is down, covered or not. If it is still down once the other is back, it is sent, unless the window covers it too.
- **A snoozed alert** sends nothing until the snooze is over, window or not. When the snooze is on inside the window or as it closes, what the window held is judged once the snooze ends: an outage still going on is sent then, and so is the recovery of one sent before the window.

______________________________________________________________________

## Seeing what was held

A held notification is not in the notification log, since nobody was sent it. One that was already waiting to be delivered is, with *maintenance: \<name>* as its reason.

- The dashboard and a check's panel say **In maintenance** while a window covers the check.
- `what_happened`, for an [AI assistant](mcp.md) or on the [admin API](admin-api.md), names the window on each outage it held a notification about, and lists all that was held, silent agents included.
- `explain_alerts` names the window that holds a check's alerts now, and on how many of its agents when it covers only some.

______________________________________________________________________

## On status pages

A [status page](status-pages.md) says nothing of a window unless **Announce it on status pages** is ticked. Then each page that shows a check it covers shows the text you give it, with its start and end, from 7 days before it opens until it closes. The window's name, tags, agents and checks are never shown there. The page's own status does not change: a check that is down is shown as down.

______________________________________________________________________

## Related

- [Alerts](alerts.md): what is sent, and snoozing one alert on one check
- [Status pages](status-pages.md)
- [Admin API](admin-api.md#maintenance-windows) and [MCP server](mcp.md): the same, for scripts and AI assistants
