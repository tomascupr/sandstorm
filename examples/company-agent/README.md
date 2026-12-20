# Can we launch the locker pilot?

Jo ran all 20 scans. Every one passed. Can the team launch on 18 May?

**[Read the sample progress report](rollout-check.md)** and follow its links back
to the two messages. The example is fictional. It shows why a passing test
still leaves a decision for Support.

Try the [private check](#check-the-decision-privately) to get a cited DM. To
give the team a file, try the [clipboard reaction](#try-it-in-a-slack-test-channel)
with the included [rollout skill](skills/decision-to-rollout/SKILL.md).

## Preview without credentials

With the CLI installed, run `ds demo` from any directory for a guided preview.
Sandstorm bundles the [decision](decision.json) and [configuration](sandstorm.json)
in its builds. Copy this example to a separate project before replacing the
fictional data or adding settings.

From the repository root, render the same prompt the Slack reaction would send.

```bash
uv sync --locked --extra slack
source .venv/bin/activate
cd examples/company-agent
ds trigger test rollout --dry-run --fixture decision.json
```

The preview shows the decision inside a `trigger_value` element. It stops before model
inference, sandbox creation and delivery. Keep `--dry-run` for an offline preview.

## Try it in a Slack test channel

The clipboard reaction belongs to **this project**. The general assistant
starter has no reaction configured. From the repository root, copy the example
into a new directory and keep this shell open.

```bash
uv sync --locked --extra slack --inexact
source .venv/bin/activate
mkdir locker-pilot &&
  cp -R examples/company-agent/skills examples/company-agent/*.json locker-pilot/ &&
  cd locker-pilot
```

In `locker-pilot`, replace `CEXAMPLE01` in both JSON files with your test channel
ID. Keep the channel list populated so the reaction works only where you expect it.
The [configuration](sandstorm.json) enables only Skill, Read and Write.

Set `E2B_API_KEY` and your [model credentials](../../docs/multi-llm.md) in this
project's private `.env` or your shell. Live tasks can incur charges. Review the
[Slack permissions](../../docs/slack.md#install-a-test-app) and tell members that
the default app learns from internal public channels it joins. Run the following
in `locker-pilot`. Choose **No** when setup offers to start immediately.

```bash
ds trigger test rollout --dry-run --fixture decision.json
ds slack manifest
ds slack setup
ds slack verify
ds slack start
```

Keep the process running. In your test channel, invite **@Sandstorm**.

1. Post the [decision text](../../docs/company-brain.md#the-launch-decision) as a new message.
2. React with 📋 (`:clipboard:`) or reply in its thread with
   **@Sandstorm Thread only: Draft a rollout plan file from the decision above.**
   Either route requests a file visible in the thread. Use one route per draft.
3. Expect a Markdown plan with Jo's deadline, both launch conditions and the source.
   Eli's availability is a suggestion. The team has yet to confirm coverage.
4. In the same thread, send **@Sandstorm Thread only: Check the rollout against this update
   and write rollout-check.md. Jo passed all 20 test scans on 14 May. Support hasn't replied.**
   The test should be closed and Support approval should still block the launch. If the
   earlier plan is unavailable, attach a copy to the request.

The check runs when you ask. If you started from a private company brain answer, share only
the decision and evidence that belong in the destination thread. Include the Slack permalink
for a clickable reference. The file turn uses the thread and supplied material.

## Check the decision privately

If learning is enabled, post the decision as a human in a joined internal public channel.
Use `/brain lockers` and choose **DM me a plan**. Sandstorm opens a private review of
the decision with a link back to Slack. This read-only turn produces text.

After Jo posts the test result as a human reply to the decision, choose **DM me a progress
check**. You can also send `Check ID` to Sandstorm using the decision ID shown in
`/brain`. The check reads up to four recent eligible replies and cites them. It cannot
confirm approval in another channel. If Support has yet to reply, approval stays open.

## Try a one-time approval

For a short draft, start the bot with `SANDSTORM_SLACK_APPROVAL_TOOLS=Write ds slack start`.
The person requesting the file can inspect the input and approve or decline that write.
The draft is visible to the thread if the write succeeds and the upload completes.
Approval covers the file write alone. Support still needs to approve the launch.
Sandstorm declines calls it cannot preview safely, including previews over 2,400 characters.
The skill instructs the agent to stop if the write is declined. The approval setting applies
to tools and cannot prevent a model from sending text replies to the thread.

## Reuse the skill

Copy [decision-to-rollout](skills/decision-to-rollout/SKILL.md) into a directory of the
same name under your project's `skills_dir`. Keep your existing permissions and review
which tools you want to enable. Slack file turns in this example explicitly allow `Skill`.
For clients that support the [Agent Skills format](https://agentskills.io/specification),
the Markdown file is self-contained.
[OpenBot's import API](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/api/openapi/skills.yaml#L273-L322)
accepts a single `SKILL.md`. The trigger and Slack delivery settings stay in Sandstorm.
