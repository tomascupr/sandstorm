# Triggers

Use a Slack reaction to request a draft in a thread, a webhook to handle
an event from another service, or a cron schedule for recurring work.
Define each job in the `triggers` array of `sandstorm.json`. Give each
trigger a unique name. Start with a prompt you can inspect offline.

## Preview a reaction

Save this example as `sandstorm.json` in an empty directory.

```json
{
  "triggers": [
    {
      "name": "rollout",
      "type": "reaction",
      "emoji": "clipboard",
      "channels": ["C123"],
      "prompt": "Draft the rollout steps for this decision by {{message.user}} in {{channel.id}}. Flag unassigned work.\n\n{{message.text}}"
    }
  ]
}
```

Save a synthetic Slack event as `decision.json`.

```json
{
  "message": {"text": "Decision. Pilot pickup lockers at North depot on Friday.", "user": "U456"},
  "channel": {"id": "C123"},
  "reaction": "clipboard"
}
```

```bash
ds trigger list
ds trigger test rollout --dry-run --fixture decision.json
```

The preview prints the rendered prompt to stdout and its status to stderr.
It needs no keys, calls no tools and creates no sandbox or run record.
Look for quoted evidence such as
`<trigger_value path="channel.id">C123</trigger_value>`. The preview
checks the template and event shape. It cannot verify Slack access, model
output, tool behavior or delivery.

To run this in Slack, replace `C123` with a channel ID, invite the app,
enable `reaction_added` and grant `reactions:read` as described in the
[Slack setup guide](slack.md). React with 📋 to an accessible message.
Sandstorm reads the exact message using `reactions.get` and replies in its
thread. The person adding the reaction is the requester. The message's
author can be someone else. Set `channels` explicitly to limit where a
reaction runs. An omitted or empty list matches any accessible channel.

## Preview rules

`--fixture` requires `--dry-run` and a UTF-8 JSON object up to 1 MB.
Use synthetic examples. Printed prompts can include anything you place in
a template or referenced fixture field.

| Trigger | Fixture fields | Template variables |
| --- | --- | --- |
| Reaction | `message` with string fields `text` and `user`, `channel` with a string `id`, and `reaction` | `{{message.text}}`, `{{message.user}}`, `{{channel.id}}`, `{{reaction}}` |
| Webhook | `body` and `headers` objects. Header values must be strings. | `{{body.issue.title}}`, `{{headers.x-event-id}}` |
| Cron | No fixture | The prompt is used verbatim |

Reaction fixtures must match the configured emoji and channel selection.
An omitted reaction defaults to the trigger's shortcode. The preview
fills in the channel when the trigger names exactly one. Other missing
values render as empty strings. The CLI reports an error for an empty
rendered prompt. Use lowercase header names in templates.

Webhook and reaction values are XML-escaped and wrapped in
`trigger_value` elements. Treat them as untrusted evidence. Limit
[enabled tools](configuration.md) to what the job needs.

**Without `--dry-run`, `ds trigger test NAME` starts a real agent.**
It uses the original prompt with placeholders intact, skips the event
checks and runs with project tools. It can incur charges and make external
changes. Slack approvals apply to Slack runs only. To save files generated
by a live test, add `--output-dir ./results`. Existing files stay untouched.
Live tests and previews both return a nonzero exit code on failure.

## Webhooks

Add an entry like this to `triggers`. Use a unique path under `/triggers/`.
Sandstorm reserves `/query`, `/runs`, `/health`, `/slack`, `/webhooks`,
`/ag-ui`, `/static`, `/assets` and their subpaths.

```json
{
  "name": "issue-triage",
  "type": "webhook",
  "path": "/triggers/issue",
  "secret": "${ISSUE_TRIGGER_SECRET}",
  "prompt": "Prioritize {{body.issue.title}}. Explain why. Reference {{headers.x-event-id}}."
}
```

Save this fixture as `issue.json` and run
`ds trigger test issue-triage --dry-run --fixture issue.json`.

```json
{
  "body": {"issue": {"title": "Login fails after password reset"}},
  "headers": {"X-Event-ID": "event-001"}
}
```

For live delivery, put a random secret in `ISSUE_TRIGGER_SECRET` on
the server and sender. Start or restart `ds serve`. The server reads
`${ISSUE_TRIGGER_SECRET}` at startup. An unset, empty or malformed
reference disables that route and logs an error. Literal secrets still
work, but keep credentials out of version control.

**Omitting the secret or setting it to an empty string opens this route to
any caller**, even with API authentication enabled. Set a secret for
every exposed trigger. Send it over HTTPS in
`X-Sandstorm-Trigger-Secret`. A missing or incorrect value on a protected
route returns 401. Sandstorm excludes this header and common credential
headers from templates. Avoid putting sensitive values into payloads or
other headers. Rendered prompts enter run history.

This request starts a live run. The HTTP payload is the value of the
fixture's `body` field. Send the headers separately.

```bash
curl --fail-with-body https://your-host.example/triggers/issue \
  -H "X-Sandstorm-Trigger-Secret: $ISSUE_TRIGGER_SECRET" \
  -H "X-Event-ID: event-001" \
  -H "Content-Type: application/json" \
  -d '{"issue":{"title":"Login fails after password reset"}}'
```

Malformed JSON returns 400. An accepted event returns 202 while work
continues in the background. Non-object JSON bodies are available as
`body.raw`. Use a relay if the sender signs events under a different
protocol. See the [Managed Agents handoff](managed-agents-interop.md).

## Cron

For a weekday brief at 09:00 UTC, add an entry like this to `triggers`
and check the next run with `ds trigger list`.

```json
{
  "name": "weekday-brief",
  "type": "cron",
  "schedule": "0 9 * * MON-FRI",
  "prompt": "Review unresolved issues using the configured tracker. Group them by owner."
}
```

`ds serve` loads schedules and webhook routes at startup. Use one
scheduler process to avoid duplicate runs. Schedules support minute
intervals. Runs can overlap. Shutdown stops running jobs and waits for sandbox
cleanup. Missed schedules are skipped during downtime, and accepted webhook
jobs have no durable queue. Check which actions finished before retrying,
make operations safe to repeat and handle duplicate events upstream. Cron and
webhook jobs have no default Slack recipient. Configure delivery explicitly.
