# Sandstorm, Claude Tag, Viktor or Grok Team Bots?

**Choose [Sandstorm](../README.md) if you want to own your team's AI assistant
in Slack.** Change the [MIT-licensed code](../LICENSE), choose a
[model provider](multi-llm.md), connect tools and decide which actions need
[approval](slack.md#approve-selected-tools). The [company brain](company-brain.md)
is optional.

You operate the app and its storage. Live agent tasks use E2B, the Claude Agent
SDK and your model endpoint. [See where data travels](faq-vs-managed-agents.md#where-does-our-data-go).
Sandstorm has no native Microsoft Teams app. Claude Tag and Viktor both offer
features Sandstorm lacks, especially for shared work and automation.

## What you can do in Slack

- **Work together.** Ask for research, compare files or draft a report. Teammates
  can stop a run. Another mention in the [same thread](slack.md#what-happens-in-a-busy-thread)
  waits for the current request to finish.
- **Schedule a follow-up.** Use [`/routine`](routines.md) for a reminder or recurring task.
  Delivery defaults to a DM. Use `/routine here` in an internal public channel
  you and Sandstorm have joined. You can run, pause, resume or delete a routine.
  To change its instructions or time, replace it.
- **Connect accounts.** Operators set up [project tools](configuration.md#mcp-servers)
  with `ds add`. With optional [Composio](https://docs.composio.dev/docs/sessions/create-and-reuse),
  [`/my-apps`](personal-apps.md) connects personal accounts for read-only requests in DMs. It supports
  Linear, Notion and five Google Workspace apps (Gmail, Calendar, Drive, Sheets
  and Docs). Operators can allow additional read tools. Personal connections
  stay out of channel requests and routines.

## Where the managed products go further

**[Claude Tag](https://claude.com/docs/claude-tag/concepts/how-it-works)** lets
anyone in a Slack channel redirect a running task by replying in its thread. You
can also use a [personal connector in a channel](https://claude.com/docs/claude-tag/concepts/personal-connectors)
and review the result before sharing it. Its [routines](https://claude.com/docs/claude-tag/users/proactivity)
can watch a channel or follow a pull request.

**Viktor** supports [Microsoft Teams](https://viktor.com/microsoft-teams) and
lets you [edit routines in chat](https://viktor.com/docs/scheduled-tasks),
[react to app events](https://viktor.com/docs/event-triggers) and
[share a connection with selected teammates](https://viktor.com/docs/integration-permissions).
In Sandstorm an operator can configure [webhooks and Slack reactions](triggers.md).
Viktor [may retrieve about 90 days of prior messages](https://viktor.com/legal/integrations)
on joining a channel. Sandstorm starts learning when invited. Its optional
[live search](company-brain.md#three-sources-three-boundaries) can find older public messages.

**[Grok Team Bots](https://docs.grok.com/grok-bot/team-bots)** let owners and
managers review lessons proposed by collaborators. Compare this with Sandstorm's
automatic indexing of eligible public Slack messages and its
[correct and forget controls](company-brain.md#correct-forget-or-stop-learning).
Grok also offers [handoffs between bots and a persistent cloud computer](https://docs.grok.com/grok-bot/overview).
For a shared assistant, evaluate Team Bots separately from
[connecting a personal Grok Bot to Slack](https://docs.grok.com/grok-bot/slack).

These are documented capabilities as of 20 December 2026. We haven't benchmarked
answer quality across products.

## What we learned from open projects

- **[CopilotKit OpenBot](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/README.md#L90-L117)**
  pairs an MIT app template with separately licensed Intelligence. You can
  [connect Sandstorm over AG-UI](openbot.md) for stateless text. Compare OpenBot's
  [approval cards](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/docs/approvals.md#L102-L152)
  and [test runs](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/api/openapi/bot-admin-routine-drafts.yaml#L209-L230)
  with Sandstorm's Slack approvals and [offline trigger previews](triggers.md#preview-a-reaction).
- **[Supermemory Company Brain](https://github.com/supermemoryai/company-brain/tree/3213a86a43c97b2950aaf7ef10f2ec0fdba757d2)**
  separates [who can read a memory](https://github.com/supermemoryai/company-brain/blob/3213a86a43c97b2950aaf7ef10f2ec0fdba757d2/src/brain/memory/read-scope.ts#L6-L31)
  from where it was written. Sandstorm checks current access and its
  [index](../src/sandstorm/brain.py) prevents a delayed event from restoring a forgotten entry.
- **[Paradigm Centaur](https://github.com/paradigmxyz/centaur/blob/9726372e15fc64722ec55125bba8e244177434d2/.agents/skills/company-context/SKILL.md)**
  checks indexed context against live sources across apps. Sandstorm
  [rechecks Slack evidence](../src/sandstorm/slack_brain.py) before posting.
  A Slack progress check can't confirm an approval recorded only in another app.
- **[OpenClaw](https://docs.openclaw.ai/concepts/memory)** keeps workspace memory
  in editable Markdown. In Sandstorm, review entries in **Home → Browse knowledge**
  and keep reusable procedures in [Markdown skills](../examples/company-agent/skills/decision-to-rollout/SKILL.md).

## What to prove before choosing

Give each assistant the same test data and two test accounts.

1. **Files.** Attach two price lists. Ask for a CSV of changed prices.
   Verify each change and try declining a file write with approval enabled.
2. **Account access.** Give only one person access to a test document.
   Ask for it in each person's DM, then in a shared channel. Check both the
   answer and the account that fetched it.
3. **Follow-ups.** Schedule a weekly brief. Verify the destination
   and local time, run it once, then pause it and check the next delivery.
4. **Evidence.** Try the [fictional locker pilot](../examples/company-agent/README.md).
   Jo's tests passed. Support still owes a sign-off. Ask what's missing, follow
   the citations, then change the source and ask again.
5. **Portability.** Run the same skill and approval policy with another
   provider. Compare the output, cost and time to finish.
