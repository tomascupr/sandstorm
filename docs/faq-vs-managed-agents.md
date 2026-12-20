# Pick an agent runtime

For the Slack products and open alternatives, see the [company agent comparison](comparison.md).
This guide covers the infrastructure behind them.

## Who should run it?

- **We want a managed Claude runtime.** Start with [Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/overview).
  Anthropic also documents a [self-hosted option](https://platform.claude.com/docs/en/managed-agents/self-hosted)
  available by request. Check what runs inside your environment and what still calls an external service.
- **We want the Slack app, knowledge rules, workflow code and approval policy in one repository.**
  Run Sandstorm. The simplest setup is a long-lived Python process, a persistent volume,
  an E2B account and a model endpoint. A small team must own configuration, upgrades and data retention.
- **We are building our own chat experience in TypeScript.** Consider the
  [Chat SDK Slack adapter](https://chat-sdk.dev/adapters/official/slack).
  You choose the agent runtime and implement the workflows, memory boundaries and authorization.
- **We already run OpenBot.** Try Sandstorm as a [connected text agent](openbot.md)
  before changing your workspace. Use the Slack app directly to try the knowledge and file flows.

## Where does our data go?

You host Sandstorm's API and local stores. A normal tool run sends the request, relevant
files and the enabled tools' configuration to an E2B sandbox. The [Claude Agent SDK](https://platform.claude.com/docs/en/agent-sdk/overview)
runs there and calls the selected model endpoint. A tool can send information to its own
service. Ordinary Slack threads can resume a paused sandbox. Read the
[deployment guide](deployment.md) before choosing a region or retention policy.

[Personal app lookups](personal-apps.md#where-the-data-goes) use an optional
Composio project for sign-in and reads. A fresh sandbox and your model receive
the question and selected app results. [Slack routines](routines.md) save their
instructions locally and post to the confirmed destination.

Sourced Slack answers use a fresh, tool-free sandbox. The model still receives the
selected evidence. The optional learning classifier can send a candidate message to
a separate model endpoint. Review those providers and any
[telemetry exports](observability.md) before using internal data.
A requirement that all computation stay on an isolated network would require a
different execution arrangement.

## What can we take with us?

| Item | How to move it |
| --- | --- |
| Prompts and [skill files](../examples/company-agent/skills/decision-to-rollout/SKILL.md) | Reuse the text. Recheck tool names, workspace paths, input limits and output expectations with a synthetic task. |
| Model settings | Use [supported provider settings](multi-llm.md). Custom gateways must implement the Anthropic Messages interface. Test streaming and tool use for the exact model. |
| [MCP tools](custom-mcps.md) | Recreate the server connection, secrets and least-privilege tool list on the destination. Review who owns the credentials. |
| Slack app | Create a separate [test app](slack.md), compare permissions and test event delivery. Slack's [agent messaging migration](https://docs.slack.dev/ai/migrating-to-agent-messaging/) is one-way. |
| Sessions, files and runs | Start a new session. Export approved inputs or outputs explicitly. [Replay](replay.md) uses saved task inputs in a fresh sandbox. It cannot transfer another runtime's session. |
| Company knowledge | The local index points back to Slack. Keep the installation, workspace access and persistent volume together. Reassess permissions and old data before switching installations. |

If you already operate both runtimes, [connect a Managed Agents session to a Sandstorm trigger](managed-agents-interop.md).
The example uses a relay with signature checks, event deduplication and a narrowly scoped payload.

## What should we budget for?

Measure a representative week of tasks. Include model usage, sandbox time,
storage, infrastructure, integrations, any optional classification and the time
spent maintaining the service. Run history reports costs when the SDK supplies
them. Compare the estimate with actual provider invoices before relying on it.
