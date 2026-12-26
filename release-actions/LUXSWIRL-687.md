Prod's agent runs on its host's network from this release on (profile `standalone-agent`), so its settings change with this deploy, never before it: with an earlier `compose.yml` they clash. In `.env.prod`, in the deploying checkout:

```
COMPOSE_PROFILES=proxy,standalone-agent
BUNDLED_AGENT=0
LUXSWIRL_SERVER_URL=https://<the address people open>
```

`make prod-deploy` refuses without `BUNDLED_AGENT=0`. Right before it, on the node, take the bundled agent's container away, since the new one takes its name: `docker stop luxswirl_agent && docker rm luxswirl_agent`. Left there, the deploy fails naming it, and that agent goes on running. Afterwards one `luxswirl_agent` runs, with the same data, and the Agents page shows the same agent, online.

To roll back to an earlier release, first put the three lines back as they were and take `luxswirl_agent` away the same way.
