# ![Sandstorm. Build the AI that runs your company. Own it.](docs/assets/sandstorm.svg)

**Sandstorm is an open-source AI teammate for Slack.** It builds a company brain
from the internal public channels you invite it to. Ask what your team decided
and get links to the original messages. Give it two spreadsheets and get back
a CSV of what changed. You host the app and decide which actions need approval.

[**Try the demo**](#try-it-without-keys) · [Slack setup](docs/slack.md#install-a-test-app) · [Compare agents](docs/comparison.md) · [Docs](docs/README.md)

## Can we launch on 18 May?

The pickup lockers passed all 20 test scans. Is that enough to open them to
customers? In this example, you run `/brain lockers` and choose **DM me a progress check**.

> **Sandstorm** · Private reply
>
> **Wait for Support.** Jo confirmed all 20 scans passed. The pilot also
> requires Support's approval, and I found no sign-off in this thread.
>
> [1 · Launch decision](docs/company-brain.md#the-launch-decision) · [2 · Jo's test results](docs/company-brain.md#the-scanner-update)

[Read the sample report](examples/company-agent/rollout-check.md) and follow
the evidence in this fictional thread. In a Slack test channel,
[add Support's reply](docs/company-brain.md#try-a-different-outcome) and see what changes.

## Try it without keys

With [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer, run this from
the repository root.

```sh
uv run --locked ds demo
```

See which words Sandstorm learns from the decision and what a 📋 reaction
would ask it to do. Add `--prompt` to inspect the exact request. After
installation the demo runs offline without Slack, a model or a sandbox.

**Ready for Slack?** Live tasks use your E2B and [model provider](docs/multi-llm.md)
accounts. Start in one internal public test channel and tell members what
Sandstorm will learn before inviting it.

- [Run the locker pilot](examples/company-agent/README.md#try-it-in-a-slack-test-channel)
  to turn a 📋 reaction into a rollout plan in the original thread.
- [Set up a general assistant](docs/getting-started.md#start-a-project)
  for research, files and operations. Choose from [seven starters](examples/README.md).

## Put Sandstorm to work

| Ask in Slack | How it works |
| --- | --- |
| “Who owns returns now?” | Sandstorm checks [company knowledge and live public search](docs/company-brain.md#what-gets-verified) when available. Matches from other channels go only to you. |
| “Compare these suppliers. Show prices, sources and gaps.” | The [research starter](src/sandstorm/starters/research-brief/README.md) uses the web tools you enable. |
| “Compare these two exports. Send back a CSV of overdue accounts.” | Attach the files in [a Slack thread](docs/slack.md#try-it-in-slack). Sandstorm works in an isolated sandbox and returns files to that thread. |
| “Open an issue for the missing sign-off.” | Connect an [MCP tool](docs/custom-mcps.md) and choose whether the requester must [approve the exact call](docs/slack.md#approve-selected-tools). |

Sourced Slack answers are read-only. Ask separately for a file or action in
the thread where it belongs. You can stop work in Slack, resume eligible
tasks in the same thread or [schedule a recurring job](docs/triggers.md#cron).

## Own the company brain

**Your team can fix what the agent remembers.** By default Sandstorm learns
from new messages in every internal public channel it joins. It saves topic
words and source references in SQLite. It skips private channels and DMs.
Before sharing a sourced answer it rechecks the evidence in Slack.
Source authors and admins can [correct or forget an entry](docs/company-brain.md#correct-forget-or-stop-learning).

**You decide when to ask a person.** Keep procedures in [Markdown skills](examples/company-agent/skills/decision-to-rollout/SKILL.md).
[Limit tools by channel](docs/slack.md#set-channel-defaults) and require
one-time approval for selected calls. Approvals are off by default.

**You run the service.** The [MIT-licensed project](LICENSE) includes the Slack
app, knowledge store, scheduler, API and clients. Live runs use E2B and the
Claude Agent SDK. [Choose a provider](docs/multi-llm.md) such as Anthropic,
Bedrock, Vertex AI, Microsoft Foundry or OpenRouter. You pay for the model
and sandbox. [Review what leaves your server](docs/faq-vs-managed-agents.md#where-does-our-data-go).

[Compare Sandstorm with Claude Tag, Viktor, Grok Team Bots and open alternatives](docs/comparison.md)
or [try the same pilot in each](docs/comparison.md#what-to-prove-before-choosing).

## See what ran and what it cost

[Deploy one worker](docs/deployment.md) with persistent storage. The
[dashboard](docs/api.md#run-history-in-the-browser) shows active work, errors
and reported costs. Inspect a run, stop it or [replay an eligible request](docs/replay.md)
from the CLI.

![Sandstorm run history with fictional tasks, status, model and costs](docs/assets/run-history.png)

[Developer guides](docs/README.md#build-a-workflow) · [Python and TypeScript](docs/client.md) · [OpenBot](docs/openbot.md) · [Release notes](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)
