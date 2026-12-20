# Observability

Sandstorm can send traces, metrics and Python logs to an OpenTelemetry collector.
Telemetry is off by default. Choose a destination you trust with run metadata,
log messages and exception details.

## Enable

The [Docker image](../Dockerfile) includes telemetry support. In a source
checkout, run `uv sync --locked --extra telemetry` with any other extras you
need. Set these variables in the server's environment or `.env` before startup.

```dotenv
SANDSTORM_TELEMETRY=1
OTEL_SERVICE_NAME=sandstorm
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

Sandstorm defaults to OTLP/gRPC. For an HTTP collector, set
`OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf` and use its base URL, typically
`http://localhost:4318`. The [HTTP exporters](https://opentelemetry.io/docs/specs/otel/protocol/exporter/)
append `/v1/traces`, `/v1/metrics` and `/v1/logs` automatically. If you set a
signal-specific endpoint such as `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, supply
the full path instead.

Use `OTEL_EXPORTER_OTLP_HEADERS` for collector authentication. Keep the header
value in your environment or secret manager. Set any of `OTEL_TRACES_EXPORTER`,
`OTEL_METRICS_EXPORTER` or `OTEL_LOGS_EXPORTER` to `none` to disable export of
that signal. Sandstorm supports OTLP export for enabled signals.

## Direct export to a tracing service

For a service that only accepts traces, start with these settings and add one
of the destinations below. To retain logs and metrics, use a collector that
routes the signals to separate destinations.

```dotenv
SANDSTORM_TELEMETRY=1
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_METRICS_EXPORTER=none
OTEL_LOGS_EXPORTER=none
```

### Langfuse

Use a project key and the project ID from Langfuse. This example uses the
[EU endpoint and v4 ingestion headers](https://langfuse.com/integrations/native/opentelemetry).
Replace both placeholders. Keep `%20` between `Bearer` and the secret key.

```dotenv
OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel
OTEL_EXPORTER_OTLP_TRACES_HEADERS=Authorization=Bearer%20SECRET_KEY,langfuse-project-id=PROJECT_ID,x-langfuse-ingestion-version=4
```

For a local Langfuse server on the same host, change the base URL to
`http://localhost:3000/api/public/otel`. In Docker, use the
[Compose overlay](../deploy/docker-compose.langfuse.yml) to reach the web service
by name. For an older installation that requires Basic auth, keep its existing
header until you upgrade the server. When switching, remove the old global
header so unrelated exporters cannot pick it up.

#### Local Compose stack

Use [Langfuse's own Compose stack](https://langfuse.com/self-hosting/deployment/docker-compose)
for local testing. Its configuration includes the storage and worker services
required by current releases. The [Sandstorm overlay](../deploy/docker-compose.langfuse.yml)
connects to that stack through an [external Docker network](https://docs.docker.com/compose/how-tos/networking/#use-an-existing-external-network).

1. Follow the upstream guide in a separate directory. Set unique secrets and
   limit published ports to your test machine. Start the stack under the
   Compose project name `langfuse`. If you already have a different project
   name, set `LANGFUSE_NETWORK` to its network name.
2. Visit `http://localhost:3000`, create a project and generate a project key.
   In Sandstorm's root `.env` set `SANDSTORM_API_KEY` and add the
   `OTEL_EXPORTER_OTLP_TRACES_HEADERS` value above. Only join a trusted
   network. Services on that network can also reach the Sandstorm API.
3. Start Sandstorm and request a trace without launching a sandbox.

```sh
docker compose -f docker-compose.yml -f deploy/docker-compose.langfuse.yml up --build --wait
curl -fsS http://127.0.0.1:8000/health
```

Look for `GET /health` in Langfuse after the next export. Sandstorm sends
traces over HTTP to `langfuse-web:3000` on this local network. Logs and
metrics stay out of Langfuse. To also [mount a project](../deploy/README.md#load-a-project), include
`-f deploy/docker-compose.project.yml` before the Langfuse overlay.

**Upgrading an older stack** requires a backup of your existing Langfuse
database. The overlay leaves the old Postgres volume alone. Follow
[Langfuse's migration guide](https://langfuse.com/self-hosting/upgrade/upgrade-guides/upgrade-v2-to-v3)
before switching a Postgres-only installation. The new stack cannot read
that volume automatically.

### Phoenix / Arize

For a [local Phoenix server](https://arize.com/docs/phoenix/self-hosting/configuration),
use the HTTP base URL.

```dotenv
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
```

### LangSmith

[Create an agent in LangSmith](https://docs.langchain.com/langsmith/trace-with-opentelemetry)
and replace the API key, agent ID and environment. This example uses the GCP US
endpoint.

```dotenv
OTEL_EXPORTER_OTLP_ENDPOINT=https://api.smith.langchain.com/otel
OTEL_EXPORTER_OTLP_HEADERS=x-api-key=YOUR_KEY,Langsmith-Agent-Id=sandstorm,Langsmith-Agent-Environment=local
```

## What gets traced

The API instruments FastAPI requests. A `POST /query` run has a `query`
span. Runtime spans include `sandbox.create` for cold starts, `agent.execute`
for agent execution and `sandbox.cleanup` for teardown. E2B lifecycle webhooks
get a separate `webhook.e2b` span. The [run history](api.md#get-runs) carries
cost and turn counts.

Sandstorm emits the following metric names before any backend-specific
translation.

- `sandstorm.requests`, `sandstorm.request.duration`, `sandstorm.errors`
- `sandstorm.sandbox.creation.duration`, `sandstorm.sandboxes.active`
- `sandstorm.agent.execution.duration`, `sandstorm.webhook.events`

The sandbox pauses event delivery when its queue fills. Remove
`sandstorm.queue.drops` from dashboards built for the previous runner.

## Verify the connection

Start the API with `ds serve --host 127.0.0.1`, then run
`curl http://127.0.0.1:8000/health`. Look for a `GET /health` server span
in the configured service after the exporter flushes. This check needs no model
call or sandbox. A real [API query](api.md#post-query) adds execution spans
and may incur provider charges.

If nothing appears, check the startup log for an OpenTelemetry import warning,
then verify the protocol, credentials and endpoint path. `ds doctor` probes
the base URL when configured. A reachable URL alone cannot confirm successful
OTLP ingestion.

From a source checkout, `uv run --locked --extra dev --extra telemetry pytest tests/test_telemetry.py`
checks both protocols with in-memory exporters.
