# Public Status Pages

A status page is a custom, branded dashboard showing the health of selected services to customers, stakeholders, or internal teams. Each page has a unique URL slug and can be **public** (no login) or **private** (requires authentication). Pages show an overall system-health indicator, per-check status with latency and 24-hour uptime, optional grouping, and auto-refresh every 20 seconds.

**Access:** **Status Pages** in the sidebar, or `/status-pages`. Public view: `/status/{slug}`. A viewer opens the pages listed; creating, managing, editing and deleting them is for editors and admins.

______________________________________________________________________

## Creating a status page

**Create New** opens a form:

| Field           | Required           | Notes                                                                                                                              |
| --------------- | ------------------ | ---------------------------------------------------------------------------------------------------------------------------------- |
| **Name**        | Yes                | 1–255 chars; shown at the top of the public page                                                                                   |
| **Slug**        | Yes                | letters a-z, digits, `-` and `_`, stored lower-case, unique; auto-generated as the kebab-case name. Public URL is `/status/{slug}` |
| **Description** | No                 | ≤1,000 chars; subtitle on the public page                                                                                          |
| **Is Public**   | No (default false) | Public = viewable by anyone with the URL; Private = requires a LuxSwirl login                                                      |

> **Security:** public pages show check names, types and current status to anyone. Don't put a check whose name gives away an internal hostname or infrastructure detail on a public page — see [Data exposure](#data-exposure).

After creating, you land on the **Manage** screen to add checks and groups.

______________________________________________________________________

## Managing layout

The **Manage** screen is a two-panel drag-and-drop editor: the left panel is your live layout (drag to reorder); the right panel (on a narrow screen, the one below) lists all checks with **agent / type / status / tag** filters and a search over names and targets. Click **+** on a check to add it at the end of the layout, then drag it there into place or into a container group: a check cannot be dragged across from the right panel. **Container Group** and **Dynamic Group**, below the layout, create groupings. Each change is saved as it is made, and shows on the public page at once. Removing a check or deleting a group never deletes the underlying checks.

### Container groups (manual)

A static, hand-picked list of checks. Add one, name it, and choose its **Sort** (manual order, name, status, latency or uptime). Add each check to the layout with **+**, then drag it into the group; a check can also be dragged from one container group to another.

### Dynamic groups (filter-based)

Auto-populate with checks matching filter criteria and update themselves as you add/remove/retag checks. Same name and sort options, plus **filter criteria**: **Agent ID**, **Tags** (comma-separated), **Type**. A check must match each criterion given; for **Tags**, one that has, or whose agent has, **any** of those listed, so a second tag adds checks rather than narrowing the group. **Without tags** leaves checks out: one that has, or whose agent has, any of those listed is not shown, whatever else it matches. `web` without `dev` shows the web checks of everything but development, and without the tag of another site's agent it shows none of that site's.

```
"All Production Checks"   → Tags: production            Sort: Status (desc)   # failing first
"Customer A - Services"   → Tags: customer-a            Sort: Name (asc)
"Database Health"         → Type: mysql,postgres  Tags: production  Sort: Status
"Agent-Specific Checks"   → Agent ID: abc-123-def       Sort: Name
```

|                 | Container group           | Dynamic group                          |
| --------------- | ------------------------- | -------------------------------------- |
| Check selection | Manual (add, then drag)   | Automatic (filter)                     |
| Updates         | Static list               | Auto-updates as checks change          |
| Best for        | A curated set of services | Broad categorization by tag/type/agent |
| Limit           | 1,000 listed checks       | 1,000 shown checks; 10 per page        |

**The whole page's filter** (**Settings** on the Manage screen, or the form of a new page) holds for every dynamic group besides the group's own: name one agent, one or more tags, or both. A page for one site then names its agent once, and a group added later shows that site alone. A check must match both filters; for tags, any one of the page's and any one of the group's. Checks and container groups you add by hand are shown whatever the filter says. If the agent is deleted, the page's dynamic groups show nothing, not every agent's checks, until you change the filter.

### Page limits

A page holds at most 500 items, a container group lists at most 1,000 checks, a page names at most 10,000 checks in all, and a page holds at most 10 dynamic groups. A dynamic group shows at most 1,000 of the checks its filter matches, and says how many more it leaves out ("and N more checks not shown", and "N not shown" on its header); the checks that are down are the first it shows. The editor and the admin API refuse a change past a limit with a `422` naming it. A page that already holds more than a limit keeps rendering: it can be saved as it stands, reordered or edited down, never grown, and only its first 10 dynamic groups show their checks; each one past them shows a note instead, on the public page and in the editor, until enough dynamic groups are removed.

______________________________________________________________________

## Public view

At `/status/{slug}` the page shows an **overall status hero**, then ungrouped checks and groups in your saved order, all of it refreshing every 20 seconds via HTMX (no full reload).

**Overall status** is computed from each check's current result. A check with no current result (none yet, disabled, or gone silent) is unknown: it is left out of the verdict and the percentage, since nothing says it is failing. A check several agents run is failing while any of them fails, and a check shown in more than one place on the page counts once.

| Indicator                         | Condition                                                                                                                                    |
| --------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| 🟢 **All Systems Operational**    | No check with a current result is failing                                                                                                    |
| ⚪ **No Known Issues**            | The same, but some checks are not shown                                                                                                      |
| 🟠 **Degraded Performance**       | None failing, at least one slower than its own [limit](checks.md#latency-limits), or a [heartbeat](heartbeats.md#what-it-shows) that is late |
| 🟡 **Partial Service Disruption** | Some checks failing, at least one passing                                                                                                    |
| 🔴 **Service Outage**             | Every check with a current result is failing                                                                                                 |
| ⚪ **Status Unknown**             | No check on the page has a current result                                                                                                    |

An outage is called only when nothing on the page is serving: while any check passes, the page reports a partial disruption and how many services are affected, whatever their share. The percentage beside it is the share of checks with a current result that are passing. A page that leaves checks out (past a [page limit](#page-limits)) says so beside its verdict and is never All Systems Operational; the checks a dynamic group matches past its limit still count in the figures, up to 5,000 of them a page. Each group's header follows the same rules (All Operational, No Known Issues, N Issues, All Down, No Data, or Not Shown for a dynamic group past the page's limit) and names its checks with no recent result. **Each check** displays its name, type, current status (Up/Down/Unknown), most-recent latency (color-coded: green \<100ms, yellow 100–500ms, red >500ms), and 24h uptime % (green ≥99%, yellow 95–99%, red \<95%; "No data" when the check has no results in the last 24 hours; never shown as 100% when a run failed). A bar of its timeline is red when any run in it failed; a run stamped slightly ahead by its agent's clock is in the current bar, and an agent whose clock runs slow has its runs drawn when they ran by the server's clock. **Groups** show a header with check count and a collapse/expand toggle; a collapsed group shows only its header. A group is drawn open unless its `collapsed` is set (by the [admin API](admin-api.md#status-pages) or MCP), and one a visitor opens or closes stays so through the refresh.

**Public vs private:** a public page (`is_public=true`) is viewable at `/status/{slug}` with no auth; a private page is shown to any signed-in user, whatever their role, and sends anyone else to the login page. The name, the path and the view button of each row in the **Status Pages** list open the page, public or private. Slugs aren't secret tokens — for sensitive internal pages, either use an unguessable slug or keep the page private.

**Rate limit:** each client address may load `/status/{slug}` and its refresh 120 times a minute each (`SECURITY__STATUS_PAGE_RATE_LIMIT`), then gets `429` until the minute is out. An open page refreshes three times a minute, so about forty viewers can share one address. The nginx example (`nginx/luxswirl.conf.example`) limits `/status/` per address as well.

______________________________________________________________________

### Planned maintenance

A page says that work is planned or in progress when a [maintenance window](maintenance.md) is marked for the status pages and covers a check the page shows. It shows the window's public text and its times, from 7 days before.

## Editing and deleting

**Edit** changes the metadata — name, slug, description, and public/private. (Use **Manage** for the layout.)

> ⚠️ Changing the **slug** breaks existing shared links — the old `/status/{slug}` will 404.

**Delete** removes the status page and its group configurations and check associations. It does **not** delete the checks, their results, or agents. The public URL then 404s and the slug becomes reusable.

______________________________________________________________________

## Data exposure

Review check and group names before making a page public.

| Visible on public pages                                      | Never exposed                         |
| ------------------------------------------------------------ | ------------------------------------- |
| Check names                                                  | Agent details (name, ID, location)    |
| Check types                                                  | Check targets and configuration       |
| Current status (up/down)                                     | Credentials                           |
| Latency                                                      | Historical event logs                 |
| 24h uptime %                                                 | Other status pages, user accounts     |
| The public text of a maintenance window marked for the pages | The window's name, and what it covers |

Use generic, customer-friendly names ("Database Server", not `db-prod-01.internal.company.com`), avoid internal IPs and admin interfaces, and consider separate public and internal pages with different detail levels.

______________________________________________________________________

## Common workflows

### Customer-facing page

Show customers the health of the services they depend on.

1. **Create New** → Name "Customer Portal Status", Slug `customer-portal`, Description "Real-time status of customer-facing services", **Is Public = true**.
1. On **Manage**, create a Container Group "API Services", add the relevant HTTP checks with **+** ("Login API", "Dashboard API", "Reports API"), and drag them into it.
1. Create a Container Group "Web Services", and add "Customer Portal" and "Documentation Site" to it the same way.
1. **View** the page, and share `https://your-domain.com/status/customer-portal`.

Use generic, customer-friendly names ("Customer Portal", not `web-prod-01`), group by visible services rather than infrastructure, and keep the description clear and reassuring.

### Internal team dashboard

Show the team the health of all internal systems.

1. **Create New** → Name "Platform Team — Production Monitoring", Slug `platform-prod`, leave **Is Public = false**.
1. On **Manage**, create a Dynamic Group "All Production Checks" — Tags = `production`, Sort by Status (descending, failing first).
1. Create a Container Group "Critical Services", add the most critical checks with **+**, and drag them into it.
1. Share `…/status/platform-prod` (requires login).

Use detailed technical names internal teams understand, dynamic groups for auto-categorization, and keep it private.

### Environment-specific pages (recommended: dynamic groups)

One page per environment, each with a Dynamic Group filtered by the environment tag, so new checks appear automatically as you tag them:

1. Create "Production Status" (slug `production`) with a Dynamic Group, Tags = `production`, Sort = Status.
1. Repeat for staging and development.

Result: `/status/production`, `/status/staging`, `/status/development`, each self-maintaining. (The manual alternative is a Container Group you add checks to — but you'd have to update it by hand.)

### Per customer / tenant

1. Tag checks per customer — e.g. Customer A's DB and API get `customer-a, database` / `customer-a, api`.
1. Create a status page per customer ("Customer A Status", slug `customer-a`).
1. Add a Dynamic Group filtered by Tags = `customer-a`.
1. Toggle **Is Public** per sharing needs.

One URL per customer (`/status/customer-a`), auto-updating as you add customer-specific checks, with isolated visibility.

### By severity / priority

Show critical services first, less important ones below.

1. Create "System Status" (slug `system`).
1. Container Group "Critical Services" at the top: add the critical checks with **+**, and drag them into it.
1. Container Group "Standard Services" below; "Monitoring & Tools" at the bottom (optionally `collapsed`, set by the admin API).

Or use Dynamic Groups filtered by `critical` / `standard` / `monitoring` tags, each sorted by Status so failures surface first.

______________________________________________________________________

## Accessibility

The public page is built for accessibility: color-coded status indicators paired with text alternatives (not color alone), proper heading hierarchy (h1/h2/h3), ARIA labels on status indicators, keyboard-accessible interactive elements with a logical tab order and visible focus, and an ARIA live region so screen readers announce auto-refresh updates.

## Performance

A page's checks and container groups are read together in a fixed number of queries, however many checks they name; each dynamic group adds its own few queries, which is why a page shows at most 10 of them and each at most 1,000 checks (see [Page limits](#page-limits)). A public page's overall status and cards are drawn at most once every 15 seconds per time range and server process, however many viewers ask, so what they show can be up to 15 seconds older than the data. An edit of the page shows at once, and a page made private stops being served at once; so does the text of a maintenance window no longer marked for the status pages; a private page is drawn for each request. For large pages, use groups, aim for **\<50 checks per page**, and split by environment or service. The 20s refresh interval is fixed.

______________________________________________________________________

## Troubleshooting

| Symptom                      | Cause and fix                                                                                                                        |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `/status/{slug}` returns 404 | Wrong slug, page deleted, or slug changed — verify on the Status Pages list                                                          |
| Wrong checks shown           | Container: open Manage and remove them. Dynamic: edit the group's filter (tags/agent/type)                                           |
| Dynamic group missing checks | The checks aren't tagged as expected — fix tags on the Checks page; the group re-populates                                           |
| Overall status looks wrong   | It's derived from current results — confirm checks are running and agents online; remove disabled/non-reporting checks from the page |
| Can't make a page public     | It was created private — **Edit** → toggle **Is Public** → Save; verify in an incognito window                                       |
| Auto-refresh not updating    | JS disabled or HTMX blocked — check the browser console/network tab; hard-refresh; disable ad blockers                               |
| Changes don't save           | Network/DB error during save — check for UI errors and server logs, disable interfering extensions, retry                            |

______________________________________________________________________

## Related

- [Dashboard](dashboard.md) — the full internal monitoring view
- [Checks](checks.md) — the checks shown on status pages, and their tags
- [Alerts](alerts.md) — alerting for the services on a status page
- [Maintenance windows](maintenance.md) — announcing planned work on a page
