# Sandstorm guides

Run your own AI assistant in Slack. Start with a task you can check, like
[comparing two supplier quotes](../examples/price-check/README.md). Then
connect the apps you use and decide what Sandstorm can do for your team.

## Try Sandstorm

| What you want to do | Where to start |
| --- | --- |
| Bring it into a workspace | [Create a project](getting-started.md#start-a-project), then [install a test app](slack.md#install-a-test-app) in one internal public channel. |
| Connect an app | [Link a personal account](personal-apps.md) for private reads, or [give the team a shared tool](custom-mcps.md) for actions. |
| Put work on a schedule | [Create a reminder or recurring task](routines.md) and choose where it goes. |
| See what Sandstorm would remember | [Run the offline demo](getting-started.md#try-a-decision-from-slack) with a fictional thread. |
| Decide whether to run it yourself | [Compare Slack agents](comparison.md) and [see where your data goes](faq-vs-managed-agents.md#where-does-our-data-go). |

## Give the team control

- **What can it remember?** The [company brain](company-brain.md) finds shared
  decisions. [Saved preferences](memory.md) tell it how you like to work.
  [Correct or forget an entry](company-brain.md#correct-forget-or-stop-learning)
  when the facts change.
- **Who gets the answer?** Check [who can see the sources](company-brain.md#who-can-see-an-answer)
  before moving from a private review to a file in a shared thread.
- **What can it do on its own?** [Limit the available tools](configuration.md#tool-access)
  and [require one-time approval](slack.md#approve-selected-tools) for selected
  calls in Slack. [Try declining a write](../examples/company-agent/README.md#try-a-one-time-approval)
  before connecting a business system.

## Build a workflow

Start with a [working example](../examples/README.md). In the fictional locker pilot,
the [skill](../examples/company-agent/skills/decision-to-rollout/SKILL.md) says
what belongs in a plan. The [project file](../examples/company-agent/sandstorm.json)
decides which tools it gets and where a 📋 reaction can start it.

- [Choose a model provider](multi-llm.md) or [use OpenRouter](openrouter.md).
- [Connect tools over MCP](custom-mcps.md) and [preview a reaction, webhook or schedule](triggers.md).
- [Stream a run over HTTP](api.md) with the [Python or TypeScript client](client.md).
- [Connect OpenBot over AG-UI](openbot.md) or [work with Claude Managed Agents](managed-agents-interop.md).

## Operate Sandstorm

Run [one worker with persistent storage](deployment.md). Use the
[dashboard](api.md#run-history-in-the-browser) to find a failed task, check
for side effects and [replay eligible requests](replay.md). For tracing,
see [OpenTelemetry](observability.md).

[Upgrade an installation](getting-started.md#upgrading-an-existing-project) ·
[Release notes](../CHANGELOG.md) · [Contribute](../CONTRIBUTING.md) ·
[Report a security issue](../SECURITY.md)
