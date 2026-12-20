# Give Sandstorm a recurring task

DM Sandstorm **Every Monday at 9am compare our top three suppliers’ public delivery rates and link the sources.** Include the suppliers’ names or URLs. Check the time, destination and task in the private preview. Choose **Schedule** to save it.

If all you need is a nudge, start with **Remind me**. A reminder posts your text without calling a model, starting a sandbox or running a tool.

| Send this in Slack | What happens after you confirm |
| --- | --- |
| `Remind me in 30 minutes to review the forecast` | A private reminder arrives once. |
| `Every weekday at 8:30am find new EU food recall notices and link the originals` | A fresh research task runs each weekday and replies in a DM thread. |
| `@Sandstorm schedule here tomorrow at 9am summarize what's still open in this thread` | In a public thread, Sandstorm reads the thread text at run time and replies there. |
| `/routine here remind me every Friday at 4pm to publish the weekly report` | The reminder appears in the public channel for everyone to see. |

**Delivery is private by default.** A mention in a channel still schedules a DM unless you say `schedule here`. A slash command with `here` posts to the channel. To target a particular thread, mention Sandstorm in a reply. Sandstorm must verify that you are a full member of the workspace. Channel delivery also requires you and the bot to belong to the same internal public channel.

Use **Home → My routines**, `/routine` or DM **My routines**. You can pause, resume, run now or delete. Run now replaces the planned delivery for a one-time task. A recurring task returns to its regular time after the run. To change instructions, delete the old routine and confirm a new one. Delete finished items to free up space. Each person can save ten routines.

## What to include

**Use `/routine` for a guaranteed preview.** Ordinary DMs and mentions can start work immediately if Sandstorm doesn't recognize the schedule. Write the time first in English. Use `in 2 hours`, `tomorrow at 14:30`, `YYYY-MM-DD at 09:00`, `every day at 9am`, `every weekday at 9am` or a day of the week.

Double-check the preview, especially near daylight saving changes. It uses the Slack time zone saved at creation, with UTC as the fallback. Recurring times skip a missing hour and run once in a repeated hour. Relative delays use elapsed time.

Give the task enough context to stand alone. Scheduled tasks start fresh. They skip original files, saved preferences, the company brain, Slack search and personal connections. Only an explicit thread destination includes earlier thread text. The scheduled prompt itself will appear at the destination. Keep confidential material out of public tasks.

## Operator setup

1. [Update the Slack manifest](slack.md#upgrade-an-existing-slack-app) for `/routine` and interactivity. The `--no-brain` manifest omits `channels:read`, which also prevents verifying public channel delivery. DM routines still work.
2. Run **one long-lived worker** with `ds slack start`, its HTTP mode, or `ds serve` with Slack HTTP credentials. Persist `.sandstorm/`. The SQLite file `routines.sqlite3` stores the task, owner, destination, timing and status. Protect that volume and its backups. Deleting a routine leaves earlier Slack posts and [run history](replay.md) in place.
3. Set `SANDSTORM_ROUTINE_TOOLS` to a comma-separated list of exact SDK tool names. The default is `WebSearch,WebFetch`. An empty value disables tools. This list can only narrow the destination’s effective tools. A project that disables web access cannot run live research. [Approval rules](slack.md#approve-selected-tools) still apply when a task runs. Plan for the requester to be online if an action needs approval.

The worker checks every 15 seconds and runs up to three tasks at a time. Each agent task uses model and sandbox credits. A late start combines missed occurrences into one run. A failed delivery, an execution error or an interrupted run pauses the routine. Check what finished before trying again. A missed one-time task that has paused needs a new future time. Removing the bot or sharing a channel removes the affected schedules when Slack sends the corresponding event. Uninstalling the app clears the workspace's schedules on receipt of the uninstall event.

For operator-owned jobs with cron expressions or external events, use [project triggers](triggers.md).
