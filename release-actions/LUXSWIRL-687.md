Prod's agent runs on its host's network from this release on (profile `standalone-agent`), so its settings change with this deploy, never before it: with an earlier `compose.yml` they clash. In `.env.prod`, in the deploying checkout:

```
COMPOSE_PROFILES=proxy,standalone-agent
BUNDLED_AGENT=0
LUXSWIRL_SERVER_URL=https://<the address people open>
```

`make prod-deploy` refuses without `BUNDLED_AGENT=0`, before anything is sent. With it, the deploy stops and removes the bundled agent's container (`luxswirl_agent`) and then starts `luxswirl_agent_host` on the same data: nothing is done on the node by hand. Afterwards `docker ps` there shows `luxswirl_agent_host` and no `luxswirl_agent`, and the Agents page shows the same agent, online.

To roll back to an earlier release, first put the three lines back as they were, and on the node, right before the deploy: `docker stop luxswirl_agent_host && docker rm luxswirl_agent_host`. The earlier `compose.yml` does not stop it, so without this two agents run on one data directory.
