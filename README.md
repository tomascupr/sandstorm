![Sandstorm. Build the AI that runs your company. Own it.](docs/assets/sandstorm.svg)

# An AI assistant for Slack, owned by your team

Ask Sandstorm to research a supplier, reconcile two spreadsheets or follow
up every Monday. It works in Slack threads and DMs. You host the
[open-source app](LICENSE), choose the model, connect your tools and
decide when Sandstorm needs your approval.

[**Set up Slack**](docs/slack.md#install-a-test-app) · [Try it without keys](#try-it-without-keys) · [Compare assistants](docs/comparison.md) · [Read the docs](docs/README.md)

## Give it real work

> **You** · @Sandstorm Compare these two quotes using last month’s quantities.
> What will the change cost us? Send me a CSV and flag anything missing.

Try the [two sample quotes](examples/price-check/README.md). One product
disappeared and one is new. The four products in both files
cost **€130 more per month**. [Check the numbers](examples/price-check/expected.csv).

- **Research a decision.** “Compare these suppliers’ delivery terms. Link the
  sources and flag what we’d need to negotiate.” [Set up research](src/sandstorm/starters/research-brief/README.md).
- **Check your own apps.** “My Linear: Which of my issues are due this
  week?” Connect Linear, Notion or Google Workspace through
  [personal apps](docs/personal-apps.md) for private, read-only lookups.
- **Act on the result.** “Open a Linear issue for the missing price.” Connect
  a [project tool](docs/custom-mcps.md) and choose whether to
  [approve the exact call](docs/slack.md#approve-selected-tools) in Slack.
- **Follow up.** “Remind me tomorrow at 9am to check the revised quote.”
  Or [schedule a recurring task](docs/routines.md) to research supplier news
  every Monday. Review the time and destination before it runs.

## Make it yours

**Teach it how your team works.** Keep procedures in [Markdown skills](examples/company-agent/skills/decision-to-rollout/SKILL.md).
Give each channel its own [tools and model](docs/slack.md#set-channel-defaults).
Start with [one of seven templates](examples/README.md) and change the
instructions in Git.

**Give it company context.** Ask “Who owns returns now?” and follow the
links back to Slack. The optional [company brain](docs/company-brain.md)
learns from new messages in internal public channels Sandstorm joins.
It checks the sources again before answering. Authors and admins can
correct or forget entries. Sourced answers run without tools. Ask separately
for a file or an action.

**Run the service yourself.** The MIT license covers the app, scheduler,
knowledge store, API and clients. Live agent tasks use E2B and the Claude
Agent SDK with [your model provider](docs/multi-llm.md). You pay for the
sandbox, model and any services you connect.
[See where data goes](docs/faq-vs-managed-agents.md#where-does-our-data-go).

[Compare Sandstorm with Claude Tag, Viktor, Grok Team Bots and open alternatives](docs/comparison.md).
Sandstorm works natively in Slack. It has no Microsoft Teams app today.

## Try it without keys

With [uv](https://docs.astral.sh/uv/) and Python 3.11+, run the demo from the repository root.

```sh
uv run --locked ds demo
```

This offline demo uses a **fictional Slack conversation** to show what
Sandstorm would remember and what a 📋 reaction would ask it to do. Add
`--prompt` to see the request. After installation it needs no network,
Slack account, model or sandbox.

For live work, [create a general assistant](docs/getting-started.md#start-a-project)
and [install a test app](docs/slack.md#install-a-test-app). Tell channel members
about automatic learning before inviting Sandstorm, or use `--no-brain` during setup.

## See what ran and what it cost

[Deploy one worker](docs/deployment.md) with persistent storage. The
[dashboard](docs/api.md#run-history-in-the-browser) shows active work, errors
and reported costs. Stop a run in Slack or [replay an eligible request](docs/replay.md)
from the CLI.

![Sandstorm run history with fictional tasks, status, model and costs](docs/assets/run-history.png)

[Developer guides](docs/README.md#build-a-workflow) · [Python and TypeScript](docs/client.md) · [OpenBot](docs/openbot.md) · [Release notes](CHANGELOG.md) · [Contributing](CONTRIBUTING.md)
