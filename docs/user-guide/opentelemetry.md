# OpenTelemetry

LuxSwirl sends its traces and metrics to an OpenTelemetry collector. A trace follows one run of a check from the agent, through the decision its result led to, to the email or webhook that told of it, with the time each step took. The metrics are the ones `/metrics` shows.

It is off until a collector is named. `/metrics` stays as it is either way.

______________________________________________________________________

## Trying it

`compose.yml` holds a collector and a trace viewer, [Jaeger](https://www.jaegertracing.io/), for this.

1. In `.env`, add `otel` to the profiles there, and the collector's address:

   ```bash
   COMPOSE_PROFILES=nginx,otel
   OTEL_EXPORTER_OTLP_ENDPOINT=http://luxswirl_otel_collector:4318
   ```

   Where the agent runs on the machine's own network (`standalone-agent` among the profiles), it reaches the collector by another address. Add that too:

   ```bash
   AGENT_OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
   ```

1. Start both, and LuxSwirl with its new settings:

   ```bash
   docker compose up -d
   ```

1. Open `http://127.0.0.1:16686` on that machine, choose the service **luxswirl-agent** and **Find Traces**.

Each trace is one run of a check. To see a whole one, make an alert on a check that fails, and look for a trace with both services in it:

```text
luxswirl-agent   CheckExecutor.run_check                    Shop, http, failed: http_status
luxswirl-agent     CheckExecutor.attempt
luxswirl-agent       VettedTransport.send               the request itself
luxswirl-server    AlertDecisionCoreService.queue            the report arrived; linked to its request
luxswirl-server      AlertDecisionCoreService.decide
luxswirl-server        AlertEvaluationCoreService.evaluate_check_result
luxswirl-server          SELECT, INSERT ...
luxswirl-server        NotificationDeliveryCoreService.deliver   email, attempt 1, sent
```

The metrics wait for a Prometheus on port 8889 of the stack's network. The viewer keeps traces in memory, so a restart empties it. `docker compose rm -sf luxswirl_otel_collector luxswirl_jaeger` takes both away. Then take the lines out of `.env` and run `docker compose up -d` again.

## With a collector of your own

Set `OTEL_EXPORTER_OTLP_ENDPOINT` to its address, with no path, and run `./setup.sh`. LuxSwirl speaks OTLP over HTTP, which collectors take on port 4318, and most tracing vendors take directly. A key or a login goes in `OTEL_EXPORTER_OTLP_HEADERS`, written `name=value`, never in the address: the agent is given the address too. Use `https://` for anything outside your own network.

The settings LuxSwirl reads are in the [settings reference](../reference/settings-reference.md#opentelemetry-otel_). It ignores OpenTelemetry's others, among them those that capture headers, choose propagators or leave addresses out: LuxSwirl sends no header, and names a trace in its own way.

## Agents on other sites

No agent needs a collector. The server's metrics hold every agent's figures, since each agent sends its own with its heartbeats, and the server's traces begin where a report arrives.

An agent that reaches a collector adds the first part of the story: the run itself, its attempts, and the sending of the report. Give it `OTEL_EXPORTER_OTLP_ENDPOINT` in its own environment. It may be another collector than the server's, as long as both end in the same place: the parts carry one trace id.

The agent that `compose.yml` runs beside the server uses the server's collector. `AGENT_OTEL_EXPORTER_OTLP_ENDPOINT` names another, and set empty it turns that agent's traces off. The server's headers are never handed to an agent, which runs the scripts of synthetic checks.

## What is sent

| From   | Traces                                                                                                                                                                                               | Metrics                                                   |
| ------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------- |
| Agent  | Each run of a check, with its attempts and, for a web or JSON check, its requests; each report and heartbeat, and its other requests to the server                                                   | None of its own: the server has them                      |
| Server | Each request but the health probes, `/metrics` and static files; each alert decision and each try at a notification; each scheduled job; the service methods and the database statements under these | Everything `/metrics` shows, by the same names and labels |

While every database connection is in use, a pass sends the [connection pool's figures](settings.md#when-the-database-connections-run-out) alone.

A report carries the results of many runs, so it is a trace of its own, linked to the runs in it. A failing check marks its span as failed, so a viewer's filter for errors finds it.

**What never leaves.** Only listed attributes are sent, each held to its shape. A check is named by its id, name and type, and an agent, an alert or any other record a step is about by its id. Its target, connection string, query, script, headers and answer are not sent, nor is an error's text: a failure is its kind, `timeout` or `http_status`. A database statement goes with every value in it replaced by `?`. A request is its route, `/checks/{check_id}`, never its address, query, headers, cookies or body, nor who sent it. A notification's destination is its provider's type. In the metrics, a check's `target` label is its scheme, host and port, as on `/metrics`. A check's name is sent as it is, so it is no place for a secret.

A check sends its target nothing new, and neither does a webhook: only the agents' requests to the LuxSwirl server name the trace they belong to.

**In the logs**, a line written inside a trace carries its `trace_id` and `span_id`.

## When the collector is down

Nothing waits for it. Checks run, alerts are sent and pages open as before. Up to 2,048 spans wait in memory, and the oldest are dropped past that. The log says once that the collector takes nothing and why, once more an hour while it lasts, and when it is back.

A stop sends what is left, within the time Docker gives: up to 3 seconds for an agent, less than one for the server.

## How much it is

At 300 web checks a minute, each with an alert on it, measured for the server and reckoned for the agent:

| From   | Spans an hour | Sent an hour | Added to its CPU |
| ------ | ------------- | ------------ | ---------------- |
| Agent  | 58,000        | 22 MB        | 0.4% of one core |
| Server | 450,000       | 220 MB       | 6% of one core   |

Most of the server's are the alert decisions, about 25 for each result: their steps and the database statements under them. A check no alert covers has no decision. `OTEL_EXPORTER_OTLP_COMPRESSION=gzip` sends less, for a collector on another network. To send a part of the traces, set on both the server and the agents:

```bash
OTEL_TRACES_SAMPLER=parentbased_traceidratio
OTEL_TRACES_SAMPLER_ARG=0.1
```

One run in ten is then followed, whole, and nine failures in ten are not. Where failures matter most, send everything and let the collector choose, with its tail sampling processor.
