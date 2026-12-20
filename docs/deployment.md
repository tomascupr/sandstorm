# Deploy Sandstorm

Run **one always-on process per installation** with a writable, persistent
`.sandstorm/` directory. The server handles concurrent requests asynchronously.
Each live run uses your model provider and E2B account. A Slack follow-up can
resume a paused sandbox when the thread and requester still match.

## Choose a host

| Installation | Suitable for |
| --- | --- |
| [Docker Compose](#docker-compose) | A single host with a persistent volume, Slack HTTP events, the dashboard and triggers |
| [Python](#run-from-source) | The same service in an existing Python environment, or a Socket Mode bot for local development |
| [Railway](../deploy/README.md#railway) | One container with a writable volume and a public HTTPS endpoint |
| [Vercel](#short-requests-on-vercel) | Short API calls that can finish within the function's lifetime |

## Before starting

1. Set `E2B_API_KEY` and credentials for [one model provider](configuration.md#providers).
   Use [the environment example](../.env.example) as a checklist.
2. Generate a private `SANDSTORM_API_KEY` of at least 32 characters. Keep
   it with trusted operators. Anyone holding it can submit work, read run
   history and cancel runs. Without it, the core API accepts anonymous calls.
   See [authentication](api.md#authentication) for key rotation.
3. Review [tool permissions](configuration.md#tool-access) and restrict
   integration credentials to the work this installation should perform.
   The default runtime can use tools autonomously. Slack approvals only
   apply to matching Slack requests.
4. For Slack HTTP events, set `SLACK_BOT_TOKEN` and `SLACK_SIGNING_SECRET`.
   Follow the [Slack setup guide](slack.md) to review scopes, learning and
   search before inviting the bot into channels.

## Docker Compose

[Docker Compose](../docker-compose.yml) reads the repository root `.env`.
Create it from `.env.example` if needed, fill in your keys and restrict
read access. The [image](../Dockerfile) includes Slack, telemetry and AG-UI
support. The build excludes local deployment settings, credentials and run data.

```sh
docker compose config --quiet
docker compose up --build --wait
curl -fsS http://127.0.0.1:8000/health
docker compose exec -T sandstorm python -c "import tempfile; tempfile.TemporaryFile(dir='.sandstorm').close()"
```

The last command checks that the service can write to its state directory.
Open [run history](http://127.0.0.1:8000/) and unlock it with your API key.
The [dashboard](api.md#run-history-in-the-browser) shows the latest 200 runs
and lets you stop active work. A stop cannot undo completed actions.

The base service uses built-in defaults. To supply your own `sandstorm.json`
and skills, start with the [project overlay](../deploy/README.md#load-a-project).
For local tracing, add the [Langfuse overlay](observability.md#langfuse).
Both use the same named state volume as the base service.

Compose publishes port 8000 on loopback. Use a reverse proxy on the same host
for remote access. The service runs as UID/GID 10001 in `/app`. If you replace
the [named volume](https://docs.docker.com/engine/storage/volumes/) with a
bind mount, make `/app/.sandstorm` writable by that account.
If your provider uses a credentials file, mount it read-only and set the
provider variable to its path inside the container.

## Run from source

From a checkout, install the locked dependencies and activate the environment.
Include `--extra agui` for [OpenBot](openbot.md) or `--extra telemetry` for
[OpenTelemetry](observability.md) if needed.

```sh
uv sync --locked --extra slack
source .venv/bin/activate
cd examples/company-agent
WEB_CONCURRENCY=1 ds serve --host 127.0.0.1 --port 8000
```

The last two commands use the [company agent example](../examples/company-agent/README.md).
Replace its directory with your project to load your own `sandstorm.json`,
skills, `.env` and state. Export credentials in the process environment or
place `.env` in the directory where you run `ds serve`. Use an account with
write access there. For services that launch a [Procfile](../Procfile), the
web command binds to the assigned `PORT` and uses one worker.

## Network and Slack

Terminate HTTPS at your proxy. Expose only the routes you need. For a Slack-only
service, route `POST /slack/events` to Sandstorm and keep the dashboard, API,
docs and other callbacks on the private network. Slack verifies the URL and
Sandstorm verifies signed requests. Allow the signature headers and unmodified
request body through the proxy.

```sh
ds slack manifest --http-url https://agent.example.org/slack/events
ds slack verify --http
```

Generate the manifest with your real URL and verify permissions after
installation. With Compose, prefix each `ds` command with
`docker compose exec -T sandstorm`. The server handles HTTP events directly.
For local Socket Mode, use `ds slack start` with a bot token and app token.
Keep one receiver for each installation.

For [streaming API responses](api.md#post-query), disable proxy buffering.
In NGINX use [`proxy_buffering off`](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_buffering)
and set timeouts to accommodate sandbox startup, the run and cleanup. Restrict
`CORS_ORIGINS` to the browser origins you serve. Give [webhook triggers](triggers.md)
their own secrets and verify [E2B callback settings](api.md#post-webhookse2b)
before opening other routes.

## Operations and upgrades

- `GET /health` checks the process. It does not test storage, Slack delivery
  or a live model call. Check that unauthenticated `GET /runs` returns 401 on a
  protected installation, then verify the dashboard with a trusted key.
- Keep a single worker and replica. Each process owns its scheduler, Slack
  event handling, pending approvals and cancellation signals. More workers can
  duplicate scheduled actions or miss approvals. A shared volume does not
  coordinate these operations.
- Protect `.sandstorm/` and backups with access controls and encryption at rest.
  `runs.jsonl` can contain prompts and replay inputs. `memories.jsonl` contains
  explicit memories. `brain.sqlite3` contains Slack source metadata, topic
  labels and corrections. `routines.sqlite3` stores [scheduled Slack tasks](routines.md),
  including prompts, owners and destinations. Apply a retention policy to backups as well.
- Before a restart, drain active runs, stop the service and back up the
  directory as a unit. Keep the same working directory or volume on upgrade.
  `docker compose down` preserves named volumes. The `-v` option removes them.
  Pending approvals, active jobs and cancellation signals cannot resume
  after a restart.

## Short requests on Vercel

[The Python entrypoint](../api/index.py) exports the packaged FastAPI app.
[vercel.json](../vercel.json) selects the FastAPI framework and allows 300
seconds per function. Use a request `timeout` comfortably below that limit
to leave room for startup and cleanup. Check [function limits](https://vercel.com/docs/functions/limitations)
for your project. The [Vercel Python runtime](https://vercel.com/docs/functions/runtimes/python)
installs the core dependencies in the checkout.

Set the API key and provider credentials in project environment variables.
Use this path only for requests that need no durable local state. Run Slack
agents, pending approvals, memory, schedules and background webhooks on an
always-on host. Run history and cancellation may differ between function
instances.
