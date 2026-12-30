# Add a second site

One server watches many places: each has an agent of its own, on a machine inside its network. This guide takes a new site from nothing to watched. Every step works on the web, over the [admin API](../user-guide/admin-api.md) and through an [AI assistant](../user-guide/mcp.md); the tool names are given.

## Before you start

- The new machine reaches the server over HTTPS and trusts its certificate ([a self-signed one takes a step](nginx-ssl.md#agents-and-a-private-certificate)). Nothing has to reach the new machine: the agent makes every connection.
- Docker with Compose runs on it.
- The server is up to date: an agent and its server run the same release.

## 1. Start the agent

1. **Make a registration key** for the site: **Settings → Registration Keys**, or `create_registration_key`. It is shown once. A key of its own can be revoked without touching another site.
1. **Get the compose file.** `get_agent_install` (`GET /api/v1/admin/agents/install`) answers with it, the server's address filled in (check it, and give `server_url` where the new machine uses another); [the agent guide](../deployment/agent.md#1-create-composeyml) shows the same file. It uses the host's network, so the agent sees the site as the machine does and a scan finds the real subnet.
1. **On the new machine**, save it as `compose.yml`, write the registration key into `LUXSWIRL_AUTH_KEY`, and run `docker compose up -d`.
1. **Approve it.** The agent waits as pending on the **Agents** page. Compare its hostname and address with the machine's, then approve (`approve_agent`).
1. **Name it and tag it** after the site (`update_agent`), such as `store-2` and the tag `store`. A check is found by its agent's tags too, so the tag picks out the whole site in filters, status pages and alerts.

## 2. Find what is there

Run `network_discover` on the agent, then `network_scan` on the network it suggests ([Jobs](../user-guide/jobs.md)). Name the ports you care about: the scan tries no others.

## 3. Make the checks

`create_checks_from_job` (`POST /api/v1/admin/jobs/{id}/checks`) makes them in one call, by a template:

```json
{
  "agent_id": "<the new agent>",
  "tags": ["store"],
  "dry_run": true,
  "template": {
    "rules": [
      {"category": "host"},
      {"ports": [8006], "check_type": "http", "scheme": "https", "tags": ["proxmox"], "verify_ssl": false},
      {"category": "web"},
      {"category": "ssh", "interval_seconds": 300},
      {"category": "other"}
    ]
  }
}
```

- The first rule that names a port takes it, so a rule for one port goes before its category's. What no rule names gets no check.
- A web check asks over `https` on a port known to speak it, and over `http` on any other: name the `scheme` where that is wrong.
- A DNS server gets a DNS check, asked for `example.com`; every other port of `other` a TCP check.
- Each check is named for its host's reverse DNS name, or its address where it has none, shares it or is on a public address. Whoever holds an address chooses that name, on a network you do not run too: `named_by: "address"` uses none.
- Each check of a port depends on its host's ping check.
- `dry_run` lists the checks and makes none. Read the list, then send the call without it.

Later, `get_scan_coverage` says which hosts and open ports of a scan still have no check.

**From another site.** To start from the checks another agent has, `export_checks` there and `import_checks` here, with the addresses changed ([Import and export](../user-guide/import-export.md)). A check that depends on another keeps doing so, by name. `dry_run` works on an import too.

## 4. Let one failure make one notification

While a check is down, the checks that depend on it, at any distance, keep quiet ([Dependency suppression](../user-guide/alerts.md#dependency-suppression)). A chain that suits a site:

```
ping the site's router
└── ping each machine
    └── the services on that machine
```

- The template makes the lower half. Have each machine's ping check depend on the router's: `set_check_dependents` on the router's check, with all their ids.
- For checks made by hand, `suggest_check_parents` names the ones that sit on a machine with a ping check, and the ones whose parent pings another machine now, as after a service moved.
- Do not use the agent's own machine as the parent. While that is down there are no results at all, and the agent's silence is told by an alert of its own (below).

## 5. Keep status pages apart

A dynamic group shows the checks of **every** agent its filter matches. A second site whose checks carry the same tags appears in the first site's groups, on public pages too. Before you tag the new checks, keep each existing page to its own site: give the page the site's agent or tag, which every dynamic group on it then takes on. To keep one group alone apart, give it an agent, or have it leave out the new site's tag (**Without tags**, `exclude_tags`). Then make the new site's page the same way ([Status pages](../user-guide/status-pages.md)).

## 6. See what your alerts cover

A **global** alert covers the new checks from the first moment, unless its own tags or types leave them out. An alert with a list of checks covers none of them until you add them. `alerting_health`, or the **Alerting** page, says what is covered by nothing, and `explain_alerts` says it for one check.

## What a cut-off site looks like

When the site loses its line, the server cannot tell it from an agent that stopped:

- The agent's card says **went silent**, and an **Agent Offline** alert is sent, once, if you have one. Make sure that you do (`add_starter_alerts` makes it): the checks themselves send nothing, since no result says that they failed.
- Its checks keep the last state they had until they are read as unknown.
- The agent goes on checking and keeps the results on its disk. Back in touch, it sends them, and the history is whole.
- An outage that began and ended meanwhile is in the history and in `what_happened`, and is not sent. One still going on is sent then.

A check of the site's public address, run by an agent **elsewhere**, tells a dead line from a dead agent.

## Move an agent to another server

An agent belongs to one server, and its history stays there.

1. On the old server, `export_checks` for the agent. It carries the checks' passwords, so keep the file safe.
1. On the new server, make a registration key.
1. On the agent's machine, set `LUXSWIRL_SERVER_URL` and `LUXSWIRL_AUTH_KEY` to the new server's, and [remove the agent's credentials](../deployment/agent.md#reset-agent-force-re-registration): they are the old server's. Results it had not sent yet go to the new server, which does not know their checks and drops them, so do this while the agent is online.
1. Approve the agent on the new server, name and tag it, and `import_checks`.
1. On the old server, archive the agent to keep its history, or delete it.
