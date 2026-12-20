# Deployment examples

Start with the [deployment guide](../docs/deployment.md) for credentials,
storage and network requirements. Run Compose from the repository root.
The [base file](../docker-compose.yml) uses the image defaults and stores
data in a named volume. Add the files below to customize one service.

## Load a project

This command mounts the [company agent example](../examples/company-agent/README.md)
and its skills read-only. Add `SANDSTORM_SLACK_APPROVAL_TOOLS=Write` to
`.env` before starting if you want to review Slack file writes.

```sh
docker compose -f docker-compose.yml -f deploy/docker-compose.project.yml up --build --wait
```

Set `SANDSTORM_PROJECT` in your shell or root `.env` to use another directory
with a `sandstorm.json` and a `skills/` subdirectory. The
[overlay](docker-compose.project.yml) mounts only these two paths.
Set `"skills_dir": "skills"` in your configuration. If your project uses
a different layout, adjust the two paths together. Grant UID 10001 read
access to these files and directory traversal. Keep secrets in the root
`.env` or your deployment's secret manager.

Use the same `-f` flags for subsequent Compose commands. Recreate the service
after replacing mounted files, changing environment variables or editing
trigger definitions.

See [Langfuse](../docs/observability.md#langfuse) to add local tracing.

## Railway

For a new service, select the repository root and its [Dockerfile](../Dockerfile).
Keep the image start command and set `PORT=8000` and `WEB_CONCURRENCY=1`.
Use one replica, disable sleeping and set [the health check](https://docs.railway.com/deployments/healthchecks)
to `/health`. Supply credentials in service variables before exposing a domain.

For durable state, mount a [volume](https://docs.railway.com/volumes) at
`/app/.sandstorm`. Railway initially mounts volumes as root. Arrange ownership
for UID/GID 10001 before relying on persistence. If that is unavailable,
choose a host that can mount writable storage for the non-root image.
Confirm the service user can create and remove a file on the volume. A green
health check alone does not establish this.

[railway.json](railway.json) is a temporary migration aid for projects
already configured to read `deploy/railway.json`. Its
[shell wrapper](https://docs.railway.com/deployments/start-command)
expands `$PORT` at runtime. Railway [retires this format on January 1, 2027](https://docs.railway.com/reference/config-as-code).
Move settings to the service dashboard or use the
[official infrastructure migration](https://docs.railway.com/infrastructure-as-code).
Review the proposed project changes before applying them.
