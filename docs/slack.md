# Run your own AI assistant in Slack

Start in a DM with a task you can verify. The [sample supplier quotes](../examples/price-check/README.md)
let you test file handling without connecting a business system. Then invite
Sandstorm to one internal test channel and see how it handles shared work.

## Try it in Slack

| What you want | What to do |
| --- | --- |
| Work on files | Attach both quotes and ask **Compare these by SKU. What’s the monthly impact? Return a CSV of the changed prices.** |
| Schedule a follow-up | Try `/routine remind me in 30 minutes to check the revised quote`. Review the preview before saving. Manage [routines](routines.md) from Home. |
| Look up a personal account | With [personal apps](personal-apps.md) enabled, run `/my-apps`, connect Linear and DM **My Linear: Which issues are due this week?** |
| Find a decision | Ask **What did we decide about returns?** Follow the numbered Slack links. For a worked example use the [fictional locker pilot](../examples/company-agent/README.md). |
| See what Sandstorm learned | Open **Home → Browse knowledge** or run `/brain lockers`. Results are private. |
| Check a launch | Choose **DM me a plan** or **DM me a progress check** on a decision. Add a human update in the source thread and run the check again. |
| Limit a question to this conversation | Start with `Thread only:`. This skips proactive Slack lookup. Ordinary tools and applicable [preferences](memory.md) remain available. |
| Search public messages explicitly | Send `Search Slack: pickup lockers`. In a channel, wider matches go only to you. Ask in a DM to combine them. |
| Stop work | Use Slack's **Stop** in the thread. `/cancel` targets your latest active request here. **Home** shows your work and a Stop control. |
| Switch models | Use `/model` to check, `/model sonnet` to choose or `/model clear` to reset. This applies to you in this channel until restart. |

A question with workspace evidence gets a read-only answer. For a file or an action,
ask in the source thread and supply the material you want used. Sandstorm keeps private
results out of the next tool session. See [how knowledge and search work](company-brain.md).

## Install a test app

You need Python 3.11+, [uv](https://docs.astral.sh/uv/), permission to create or install
a Slack app, an E2B account and a [model provider](multi-llm.md). Start at the repository root.

```sh
uv sync --locked --extra slack
source .venv/bin/activate
ds demo
ds slack manifest
```

Read the manifest before installing. The default subscribes to messages in **every
internal public channel the bot joins**. It has no automatic channel-join permission.
Get workspace approval and inform members of the data flow before inviting the app.
Start with fictional data.

Choose your installation settings. Keep the saved runtime values in sync with the manifest.

| Installation | Flags for both `ds slack manifest` and `ds slack setup` | Runtime |
| --- | --- | --- |
| Public learning and optional public search | Defaults | `SANDSTORM_SLACK_BRAIN=1` and `SANDSTORM_SLACK_SEARCH=1` |
| Live search without learning | `--no-brain` | `SANDSTORM_SLACK_BRAIN=0` |
| Learn from joined channels without live search | `--no-search` | `SANDSTORM_SLACK_SEARCH=0` |
| Thread workflows only | `--no-brain --no-search` | Both set to `0` |

For Socket Mode, change into your [project](getting-started.md) and run `ds slack setup`
with the selected flags. The wizard opens Slack with the manifest. Choose the workspace,
create and install the app, then enter the bot token from **OAuth & Permissions**.
In **Basic Information** generate an app-level token with `connections:write`.
The wizard hides input and saves the values in the project's `.env`. You can skip the
signing secret in Socket Mode. Leave the file out of Git.

Choose **No** at the start prompt for a chance to verify the installation first.
Set `E2B_API_KEY` and your model credentials in the project environment, then run

```sh
ds slack verify
ds slack start
```

The check calls Slack and compares granted scopes and transport settings. It cannot
confirm that Slack will deliver each event or that every feature is enabled on your plan.
Keep the process running. In Slack, invite **@Sandstorm** to the test channel.
The first live agent task can incur model and sandbox charges.

## Upgrade an existing Slack app

**Test in a second app first.** [Migration to Slack agent messaging](https://docs.slack.dev/ai/migrating-to-agent-messaging/)
is one-way. Slack has [announced the transition from assistant messaging](https://docs.slack.dev/changelog/2026/08/20/agent-updates/).
Sandstorm still handles legacy assistant start and context events during migration.

1. Save your existing app configuration. Generate the manifest for your chosen transport and features.
   Include the new `/routine` and `/my-apps` commands and enable interactivity.
2. Compare the app name, command names, scopes, interactivity URL and subscriptions. Keep
   deployment-specific settings. Use `agent_view`, enable the [Tasks tab](https://docs.slack.dev/changelog/2026/11/18/agent-tasks-tab/)
   and leave static prompts empty. Slack rejects [dynamic prompts](https://docs.slack.dev/reference/methods/assistant.threads.setSuggestedPrompts/)
   when static ones are configured.
3. Apply the manifest, reinstall the app for changed grants and restart Sandstorm with
   matching environment settings. Verify the app, then test Messages, Home, a mention,
   a file upload, Stop, `/brain` and a correction in a test channel.
4. If public search is unavailable, the brain and ordinary thread tasks still work
   independently. For a workspace that cannot install the search scope, regenerate
   with `--no-search`.

## Approve selected tools

Approval prompts are **off by default**. An operator can add one setting to the bot
process and restart it.

```dotenv
SANDSTORM_SLACK_APPROVAL_TOOLS=Write,Bash,mcp__linear__*
```

Use exact case-sensitive SDK tool names, `mcp__<server>__*` for an entire MCP server
or `*` for every SDK tool. Set [allowed_tools](configuration.md) separately.
The approval list grants no access. Check which tools the project, channel and
starter actually expose.

The [SDK hook](https://platform.claude.com/docs/en/agent-sdk/hooks) pauses the call.
The requester gets a private card with the tool, run ID and arguments. Only that
person can select **Approve once** or **Decline**. The call is declined on cancellation,
delivery failure, timeout after 90 seconds, or when the input appears sensitive or
exceeds the 2,400-character preview. A repeated click cannot authorize a second call.

These checks apply to Slack tool calls, including reaction workflows and
[scheduled Slack tasks](routines.md). Text replies, file delivery, HTTP queries,
project cron jobs and webhooks run without this check.
Approval of a shell command covers everything the command can do.
Prefer narrowly scoped tools and credentials. A requester's click is not an
independent manager sign-off. See the [approval example](../examples/company-agent/README.md#try-a-one-time-approval).

## Set channel defaults

In `sandstorm.json`, use channel IDs as keys. Restart after changing tools.

```json
{
  "channels": {
    "CEXAMPLE01": {"starter": "support-triage", "model": "sonnet"},
    "CEXAMPLE02": {"allowed_tools": ["Read", "Glob", "Grep"]}
  }
}
```

A channel tool list overrides the project list. A starter on its own can only narrow
that list. A model choice from `/model` takes precedence over the channel and project.
Channel starters supply instructions and defaults. You still configure the actual
integrations and credentials. Keep a test channel separate from channels with write access.

## Use HTTP instead of Socket Mode

Run **one long-lived worker** with persistent storage. Prepare a test app and get
`SLACK_BOT_TOKEN` and `SLACK_SIGNING_SECRET`. Set the feature switches and provider
credentials in the service environment. Put a TLS proxy in front of the service.

```sh
ds slack manifest --http-url https://agent.example.org/slack/events
ds slack verify --http
ds slack start --http --host 127.0.0.1 --port 3000
```

Replace the example hostname. Start the endpoint before enabling subscriptions so
Slack can verify the URL. The HTTP manifest points events, interactions and slash
commands to `POST /slack/events`. The standalone service also serves `GET /health`.
Alternatively, `ds serve` handles the same Slack route alongside the API. Protect
the [other API routes](api.md) with `SANDSTORM_API_KEY`.

Run just one delivery mode for each installation. Bolt verifies Slack signatures.
[Event acknowledgement](https://docs.slack.dev/apis/events-api/) happens before
the sandbox work. Duplicate event IDs are filtered in memory. Active approvals,
cancellation, model selections and thread queues live in that worker. A restart can
interrupt an acknowledged job. Inspect any external effect before retrying.
See [deployment](deployment.md) for storage, networking and container configuration.

## What happens in a busy thread?

- The bot serializes requests by workspace, channel and parent message. It reads
  up to three [pages of replies](https://docs.slack.dev/reference/methods/conversations.replies/),
  keeps the opener and up to 39 prior replies within a 32,000-character history
  budget, and tells you when context is incomplete. Include key evidence in your
  request if the thread is long.
- A paused sandbox can resume for the same requester in that thread when workspace,
  sharing and saved preferences still match. Another participant gets fresh execution
  with the visible thread. Files may need to be attached again after expiry.
- Attachment intake prioritizes the current request. Limits are 20 files, 50 MiB
  total and 10 MB of text. Slack-hosted files use safe, unique names. Bot uploads
  are skipped on subsequent downloads. Generated files need `files:write`.
- [Agent sessions](https://docs.slack.dev/ai/agent-sessions/) show progress and
  [Stop](https://docs.slack.dev/reference/events/agent_session_stopped/).
  A participant can stop a shared session. A click cannot undo an action that
  already finished. If streaming fails, the bot tries a regular reply without
  repeating the task.

For a missing command, compare the installed manifest and rerun `ds slack verify`.
For an empty knowledge view, check [source eligibility and access](company-brain.md).
For a missing output, check the thread for an attachment warning and ask the operator
to look up the run ID in [history](api.md).
