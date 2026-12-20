# Observability

Sandstorm can send traces, metrics and Python logs to an OpenTelemetry collector.
Telemetry is off by default. Choose a destination you trust with run metadata,
log messages and exception details.

## Enable

Install the telemetry extra with `pip install "duvo-sandstorm[telemetry]"`.
For a source checkout, use `uv sync --extra telemetry` and include the other
extras you need. Set these variables in the server's environment or `.env`
before startup.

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

This example uses [Langfuse's EU endpoint](https://langfuse.com/integrations/native/opentelemetry).
Replace `BASE64_CREDENTIALS` with the base64 encoding of `public_key:secret_key`
without a trailing newline. For a local Langfuse instance use
`http://localhost:3000/api/public/otel`.

```dotenv
OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20BASE64_CREDENTIALS,x-langfuse-ingestion-version=4
```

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
- `sandstorm.agent.execution.duration`, `sandstorm.queue.drops`, `sandstorm.webhook.events`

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

From a source checkout, `uv run --extra dev --extra telemetry pytest tests/test_telemetry.py`
checks both protocols with in-memory exporters.
