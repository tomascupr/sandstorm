# Your first Sandstorm task

Set up your own assistant for research, files and operations. You can try
the demo without an account or [start a project](#start-a-project) and
[compare two sample quotes](../examples/price-check/README.md).
Live agent tasks use E2B and a model provider.
If you already have a project, [skip to Slack setup](#connect-a-slack-test-workspace).

## Try a decision from Slack

This example uses a fictional Slack thread about a pickup locker pilot.
From the root of this checkout, use [uv](https://docs.astral.sh/uv/) and
Python 3.11 or newer. The first run installs the locked dependencies.

```bash
uv run --locked ds demo
uv run --locked ds demo --prompt
```

Look for **scanner** and **lockers** in the topic list. A teammate can
find the decision later using either word. The second command prints
the exact request a clipboard reaction would send in the
[example project](../examples/company-agent/README.md). Both previews
work offline after installation.

## Start a project

Install the Slack integration and activate the CLI in this shell.

```bash
uv sync --locked --extra slack
source .venv/bin/activate
```

Keep the environment active when you change directories. You can omit
`--extra slack` for CLI use alone. To add the [Python client](client.md)
later, run `uv sync --locked --extra slack --extra client` at the checkout
root. Include every extra you want to keep on each sync.

From a directory where you want to create a project, run `ds init`.
Accept the default starter for the commands below.

```bash
ds init
cd general-assistant
ds doctor
```

The wizard creates `sandstorm.json`, a README and `.env.example`. It
prompts privately for missing settings. Press Return to finish without
saving credentials. For live runs you need `E2B_API_KEY` and a model
provider. The default uses `ANTHROPIC_API_KEY`. For other providers,
follow the [provider guide](multi-llm.md).

Set credentials in your shell or in the new project's private `.env`.
Exported values take precedence. Sandstorm leaves the parent directory's
`.env` behind. Keep credentials out of version control.

`ds doctor` checks `sandstorm.json` and resolves the settings for MCP servers
enabled by the default tool policy. It never starts those servers. It also
checks configured services, including E2B and Slack when available.
`ds doctor --deep` also creates a temporary sandbox and uses E2B credits.
For scripted setup, `ds init --list` shows the catalog and
`ds init research-brief my-brief` creates a named project without prompts.
Use `--force` only if you intend to replace existing starter files.

## Run a task and keep the result

**Live tasks can incur sandbox and model charges.** Check commands with
`ds --help`. Sandstorm suggests a correction for a close misspelling.
Other unrecognized words are shorthand prompts. Use `ds query "…"` to
send a prompt that looks like a command. Try a small text file in the
new project.

```bash
printf '%s\n' 'Jo owns the scanner test. Support approval is still open.' > pilot-notes.txt
ds "Read pilot-notes.txt and write a launch checklist in rollout.md" \
  -f pilot-notes.txt --output-dir results
```

`ds "…"`, `ds query "…"` and `ds run "…"` run the same one-off task.
Repeat `-f` for up to 20 UTF-8 files totaling 10 MB. The JSON API also
takes text inputs. Attach PDFs, spreadsheets and other binary files in
[Slack](slack.md).

`--output-dir` saves returned files after a successful run. Check the
reported paths. If a target already exists, choose another directory.
Without the option, the CLI leaves no local copies. Use `--json-output`
for raw events, including any returned files.

## Connect a Slack test workspace

From the same project, review the manifest before creating a test app.

```bash
ds slack manifest
ds slack setup
```

The default app learns from eligible messages in internal public channels
it joins. Let teammates know before inviting it. Add `--no-brain` to both
commands to skip automatic learning, or `--no-search` to omit public
workspace search. Both options can be combined.

The wizard opens Slack's setup page and saves tokens in `.env`. Choose
**No** when asked to start immediately so you can check permissions first.

```bash
ds slack verify
ds slack start
```

Invite the app to a test channel, attach your notes and ask
`@Sandstorm Draft a launch checklist from this file.` Use `/brain` to
inspect, correct or forget learned knowledge. See [Slack setup](slack.md)
for tool approvals, HTTP delivery and troubleshooting.

## Add tools or run a server

`ds add --list` shows bundled integrations. For example, `ds add linear`
updates the current project and prompts for missing credentials.
[Custom MCP servers](custom-mcps.md) preserve existing tool permissions.
If the CLI reports disabled tools, add the specific names you intend to
permit to `allowed_tools` in `sandstorm.json`.

To use the API locally, start the server from the project directory.

```bash
ds serve --host 127.0.0.1
```

Open [the dashboard](http://127.0.0.1:8000/) to inspect server run history.
One-off CLI queries run independently. Set `SANDSTORM_API_KEY` to a
secret of at least 32 characters before exposing the API. Anyone with
that key can see shared history and run tasks. See the [API guide](api.md)
and [deployment guide](deployment.md).

## Upgrading an existing project

- Update the checkout and repeat the locked sync with your extras.
  `ds upgrade` targets an installed PyPI package.
- Test the new Slack manifest in a separate app first. Slack's
  [migration to agent messaging](https://docs.slack.dev/ai/migrating-to-agent-messaging/)
  is one-way. Reinstall after scope changes and run `ds slack verify`.
- [Custom gateways](multi-llm.md#custom-gateway) need a dedicated
  `ANTHROPIC_AUTH_TOKEN` and support for Anthropic Messages.
- The runtime refreshes its SDK automatically. To add the new document
  tools to an existing sandbox image, [rebuild the E2B template](configuration.md#runtime-provider).
  A template build uses E2B credits.
