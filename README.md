# Sandstorm

**Build the AI that runs your company. Own it.**

Sandstorm is an open-source company agent that works in Slack. It learns where your
team makes decisions, finds the original evidence and helps people act on it.
You control its memory, tools and approvals.

[Try the demo](#try-it-without-keys) · [Connect Slack](docs/slack.md) · [How it learns](docs/company-brain.md) · [Compare agents](docs/comparison.md) · [Deploy](docs/deployment.md)

## Take a decision from Slack to launch

> **Operations** · We agreed to pilot pickup lockers for 20 customers. Jo owns the scanner test.
> Launch requires a passing test and Support approval.
>
> **Jo** · All 20 test scans passed.
>
> **You** · Select **DM me a progress check** on the locker pilot.
>
> **Sandstorm** · **Support approval is still open.** Jo confirmed all 20 test scans passed.
> I found no sign-off in this thread.
> [1] Launch decision · [2] Jo's test results

This example shows a private progress check. Sandstorm verifies the Slack messages
before replying. Open the numbered links to check its interpretation.

1. **Find the decision.** Invite Sandstorm to an approved public channel. It quietly
   learns topic words and source references for decisions, owners, processes and facts.
   Open **Home → Browse knowledge** or run `/brain lockers` to inspect the result.
2. **Make the plan.** Choose **DM me a plan** for a private, cited review. For a file
   the team can use, the [rollout example](examples/company-agent/README.md) turns a
   clipboard reaction into a Markdown plan in the original thread.
3. **Decide what can run.** Give the agent a small set of tools. Require the requester
   to approve selected calls, such as a write to an issue tracker. Existing automation
   continues by default.
4. **Check what changed.** After someone reports progress in the thread, choose
   **DM me a progress check**. Sandstorm compares the decision with recent replies.
   Anyone with access can inspect the evidence. The source author or an admin can
   correct or forget an entry.

## Try it without keys

From this checkout, use [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer.

```sh
uv sync --locked --extra slack
source .venv/bin/activate
ds demo
ds demo --prompt
```

The offline demo runs the real local classifier on the fictional decision and
shows the exact task a reaction would start. It stops before contacting Slack,
a model or a sandbox.

For live work, [create a project](docs/getting-started.md), set your E2B and
[model provider](docs/multi-llm.md) credentials, then connect a test workspace.

```sh
ds init
cd general-assistant
ds slack manifest
ds slack setup
ds slack verify
ds slack start
```

Accept the default starter. Choose **No** when the wizard offers to start immediately
so you can verify the installation first. The default learns from eligible messages
in **every internal public channel the bot joins**. Inform members and review the
[Slack setup](docs/slack.md) before inviting it. Use `--no-brain` or `--no-search`
with the manifest and setup commands to disable either feature.

## One teammate for everyday work

| Ask in Slack | What to expect |
| --- | --- |
| “Who owns the returns process?” | A lookup across eligible company knowledge and public Slack messages. In channels, wider matches are shown privately to the requester. |
| “Compare these suppliers and link to current prices.” | Research with the web tools you enable. Ask for the sources and any missing evidence. |
| “Read these two spreadsheets and send back the accounts that changed.” | Files from the thread enter an isolated sandbox. Generated files return to the thread. |
| “Open an issue for the missing sign-off.” | A separate action through a configured [MCP tool](docs/custom-mcps.md), with an optional [one-time approval](docs/slack.md#approve-selected-tools). |
| “Make this a weekly report.” | An operator can add a [scheduled trigger](docs/triggers.md) and preview the request before enabling it. |

Sourced Slack answers are read-only and use a fresh session. Ordinary tool tasks can
resume a paused sandbox for the same requester in a thread. You can stop a run in
Slack, inspect server history and [replay eligible prompts](docs/replay.md)
in a fresh sandbox. Live work incurs provider and sandbox costs.

![Sandstorm run history with fictional tasks, status, model and costs](docs/assets/run-history.png)

## What you own

The [MIT-licensed code](LICENSE) includes the Slack app, knowledge store,
approval logic, API, scheduler and clients. Knowledge lives in SQLite. Saved
preferences and server history use local files. Skills are readable Markdown.

You host the service. Execution uses **E2B** and the **Claude Agent SDK**.
Choose direct Anthropic, Bedrock, Vertex AI, Microsoft Foundry, OpenRouter or
a compatible Anthropic Messages gateway. The sandbox, model and connected tools
receive data needed for their work and have their own terms. Protect storage and
review [data handling](docs/company-brain.md) before using internal information.

Start with one worker and persistent storage. The [comparison](docs/comparison.md)
covers Claude Tag, Viktor, Grok Team Bots, OpenBot, Supermemory Company Brain,
Centaur and OpenClaw. For runtime choices see [the migration guide](docs/faq-vs-managed-agents.md).

## Build on Sandstorm

- **Configure** [Project settings](docs/configuration.md) · [Saved preferences](docs/memory.md) · [OpenRouter](docs/openrouter.md) · [Skills and triggers](examples/company-agent/README.md)
- **Integrate** [HTTP and SSE](docs/api.md) · [Python](docs/client.md) · [TypeScript](clients/typescript/README.md) · [OpenBot and AG-UI](docs/openbot.md) · [Claude Managed Agents](docs/managed-agents-interop.md)
- **Operate** [Deployment](docs/deployment.md) · [OpenTelemetry](docs/observability.md) · [Release notes](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)
