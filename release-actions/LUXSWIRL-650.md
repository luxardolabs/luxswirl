# LUXSWIRL-650: a TCP check keeps its port, a check that cannot load says so, and latency is the target's own

- **Checks that read "unknown" because the agent could not load them turn down, with the reason, and their alerts fire.** Before upgrading, list what has never reported (Checks, status Unknown), and fix or disable it.
- **TCP, HTTP and DNS latencies drop.** They held the agent's own waiting: a TCP check's name lookup, and every due check starting in the same instant. Charts show a step at the upgrade. Set latency thresholds again from the new figures.
- **Checks start spread over up to 5 seconds**, or a tenth of their interval if that is shorter, so the first results after an agent starts can come that much later. Each keeps its own interval. `main_loop_sleep` in an agent's config file is no longer read.
- **Open each MySQL check made in the web UI and save it again** if it has no connection string or query: the form did not keep them. The same for a check whose "Verify SSL" was unticked there, which has gone on verifying.
- **A TCP check needs a port**, in its target (`host:port`, `[address]:port`) or in `port`. An API, MCP or import client that sends neither, or two that differ, gets a 422, as does one that sends `port` for a type that has no use for it (ping, http, json, mysql, postgres, synthetic). Checks already stored are left as they are.
- **`null` clears a setting** in a `PATCH`, a clone, and MCP's `changes`, where it was ignored. A client that sends it to mean "no change" leaves the field out instead.
- **`ping://`, `dns://` and `tcp://` in a bulk create take a host alone** (and a port, for tcp). One with a path, a query or a user is refused, and so is `json://`.
- **Upgrade the server and every agent together.**
