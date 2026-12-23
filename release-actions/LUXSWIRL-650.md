# LUXSWIRL-650: a TCP check keeps its port, a check that cannot load says so, and latency is the target's own

- **Checks that read "unknown" because the agent could not load them turn down, with the reason, and their alerts fire.** Before upgrading, list what has never reported (Checks, status Unknown), and fix or disable it.
- **TCP and HTTP latencies drop**, TCP to the connect alone: it held a name lookup and the agent's own waiting. Charts show a step at the upgrade. Set latency thresholds again from the new figures.
- **A TCP check needs a port**, in its target (`host:port`, `[address]:port`) or in `port`. An API, MCP or import client that sends neither, or two that differ, gets a 422, as does one that sends `port` for a type that has no use for it (ping, http, json, mysql, postgres, synthetic). Checks already stored are left as they are.
- **Upgrade the server and every agent together.**
