# Sandstorm, Claude Tag, Viktor or Grok Team Bots?

The first decision is who will run your agent. If you want a vendor to handle
hosting and upgrades, start with the managed options below. If you want to
change **what the agent remembers, what counts as evidence and which actions
require a person**, try Sandstorm.

The [MIT-licensed project](../LICENSE) includes the Slack app, knowledge index,
approval policy and execution code. You run the service, maintain a persistent
volume and pay for the model and E2B. [See where data travels](faq-vs-managed-agents.md#where-does-our-data-go).

[Compare Slack agents](#compare-the-same-job) · [Explore open projects](#what-we-learned-from-open-projects) · [Run the same pilot](#what-to-prove-before-choosing)

## Compare the same job

Operations agrees on a pilot in Slack. Engineering reports that the tests passed.
Support still owes a sign-off. The question is **“Can we launch?”** Give each
agent the [same two messages](company-brain.md#walk-through-a-decision) and
trace its answer to the evidence. In Sandstorm, run `/brain lockers` and
choose **DM me a progress check**.

| Product | When it makes sense | What to check in a pilot |
| --- | --- | --- |
| [Claude Tag](https://support.claude.com/en/articles/15594475-what-is-claude-tag) | You want a managed teammate in Slack. It can schedule its own follow-ups. Owners can edit channel and workspace memory and review task activity. | Ask it to follow up with Support next week. Sandstorm's private progress check runs on request. Operators can configure [scheduled tasks](triggers.md). |
| [Viktor](https://viktor.com/docs/data-and-privacy) | You want a hosted agent with integrations, skills and routines. Its [Slack policy](https://viktor.com/legal/integrations) permits an initial look back of roughly 90 days when joining a channel. | Ask about a decision made before installation. Sandstorm starts learning on invitation. Eligible [live Slack search](https://docs.slack.dev/apis/web-api/real-time-search-api/) can find earlier public messages. |
| [Grok Team Bots](https://docs.grok.com/grok-bot/team-bots) | You want shared workflows across Slack and other surfaces, with owner or manager review of collaborators' proposed lessons. Grok Bot also offers a [persistent cloud computer and handoffs between bots](https://docs.grok.com/grok-bot/overview). | Change a shared lesson, then run a task with someone else's account. Compare the review and credential model. Sandstorm learns eligible public references automatically and uses operator-configured integration credentials. |
| [Sandstorm](../README.md) | You want to own the Slack application, knowledge rules and run history, reuse a skill across providers and decide when a tool pauses. | Change or forget a source, repeat the question, then decline a file write. Inspect both the Slack response and the stored data. |

For a shared agent, compare Grok **Team Bots** separately from
[connecting a personal Grok Bot to Slack](https://docs.grok.com/grok-bot/slack).
Shared memory, who can change it and whose apps a task uses matter more here than the model name.

This comparison draws on product documentation and open repositories reviewed on
20 December 2026. Features and access tiers change. We have no independent benchmark
of these products' answer quality.

## What we learned from open projects

Several projects already build serious team agents. These are the design choices
you can inspect, reuse or change in Sandstorm.

| Project | Design worth studying | How it shows up here |
| --- | --- | --- |
| [CopilotKit OpenBot](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/README.md#L90-L117) | Its MIT application template connects to a backend distributed as images and separately licensed Intelligence. It supports [external agents](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/docs/agent-frameworks.md#L18-L31), [approval cards](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/docs/approvals.md#L102-L152) and [routine previews](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/api/openapi/bot-admin-routine-drafts.yaml#L209-L230). | Use the official [AG-UI adapter](openbot.md) for stateless text, [preview a trigger](triggers.md) without executing it and review a specific tool call in Slack. The full Slack agent works without an OpenBot service. |
| [Supermemory Company Brain](https://github.com/supermemoryai/company-brain/tree/3213a86a43c97b2950aaf7ef10f2ec0fdba757d2) | The Apache-2.0 app uses Supermemory for storage. Its [read scopes](https://github.com/supermemoryai/company-brain/blob/3213a86a43c97b2950aaf7ef10f2ec0fdba757d2/src/brain/memory/read-scope.ts#L6-L31) and [handling of delayed edits](https://github.com/supermemoryai/company-brain/blob/3213a86a43c97b2950aaf7ef10f2ec0fdba757d2/src/brain/slack/event-store.ts#L300-L353) make good review cases. | [The index](../src/sandstorm/brain.py) tracks the original workspace, channel and message version. [Reads](../src/sandstorm/slack_brain.py) use current access. An old event cannot restore a forgotten entry. |
| [Paradigm Centaur](https://github.com/paradigmxyz/centaur/tree/9726372e15fc64722ec55125bba8e244177434d2) | A Slack teammate running in Kubernetes sandboxes. Its [company-context skill](https://github.com/paradigmxyz/centaur/blob/9726372e15fc64722ec55125bba8e244177434d2/.agents/skills/company-context/SKILL.md) checks indexed context against live sources across systems. | Treat a match as a pointer. Sandstorm checks Slack twice, including before releasing a sourced answer. If approval lives in a separate system, a Slack-only progress check must leave it unconfirmed. |
| [OpenClaw](https://docs.openclaw.ai/channels/slack) | Its [workspace memory](https://docs.openclaw.ai/concepts/memory) is readable Markdown. A person can inspect and edit what the agent uses. | Give people direct control. Use **Home → Browse knowledge** to inspect and change entries. Keep reusable procedures in [plain skill files](../examples/company-agent/skills/decision-to-rollout/SKILL.md). |

## What to prove before choosing

Run [the locker pilot](../examples/company-agent/README.md) in a test channel.
Use the same evidence for each product.

1. **Find the decision.** Ask who owns the scanner test. A useful answer names Jo,
   cites the original message and distinguishes Eli's suggestion from a commitment.
2. **Control the audience.** Ask in another channel. Verify that the shared answer
   contains no details from the source channel. Check the requester's private view.
3. **Review the work.** Request a rollout file with approval required for `Write`.
   Decline once. Approve a fresh request and inspect the file. Neither action counts
   as Support signing off.
4. **Check the outcome.** Post a passing scan result. Ask what is still blocked.
   The remaining item is Support approval. Edit or forget the original decision
   and confirm the next lookup reflects the change.
5. **Change the runtime.** Reuse the same skill and policy with a second
   [provider](multi-llm.md). Check tool use, citations, cost and latency again.

The longer-term goal is to carry one decision through assigned work, an authorized
change and verified completion across systems. Today's built-in checks read Slack.
Connecting another system requires a configured tool, suitable permissions and a
separate action request. Sandstorm has no automatic cross-system reconciliation,
personal OAuth broker or fleet of background workers.
