# Saved preferences

Use a preference when you want to tell Sandstorm how you work.
Use [company knowledge](company-brain.md) when you need a decision, its Slack source
or a progress check.

## Choose who benefits

| Example in Slack | Audience for ordinary agent work |
| --- | --- |
| `/remember Send me short summaries in Czech` | You, in your DMs with Sandstorm. Your personal preferences stay out of channel replies. |
| `/channel-remember Show weekly demand by depot` | Everyone using Sandstorm in this conversation. |
| `/team-remember Use EUR in management reports` | Verified full members of this Slack installation. On Enterprise Grid this can span the enterprise. |

A shared preference can influence other people's answers. Team preferences require
verified membership. In Slack Connect conversations, only settings for that conversation
are eligible. Avoid storing secrets, personal details or instructions that grant access.

## Review and remove

`/memories` opens a private list of up to 12 recent matches. Add a scope or a search
term to narrow it. You can also review personal preferences on the Home tab.

```text
/memories user
/memories channel depot
/memories team EUR
/forget team EUR
```

Use **Forget** to remove a single preference after confirmation. The slash command
`/forget` removes all of your matching entries immediately, ignoring case.
Omitting the scope searches your personal and team entries and those you created in
the current conversation. Only the author can erase a preference, even when it is
shared. To change it, forget the old one and save the new wording.

Sandstorm selects eligible preferences before a normal turn and adds them to model
context in team, channel and personal order. A preference is never approval for a
tool. Changing or removing one prevents the next Slack turn from resuming the old
preference set in a paused sandbox. This does not recall copies already used by a run,
saved in a backup or posted to Slack. Answers based on retrieved Slack evidence and
[text-only AG-UI turns](openbot.md) omit preferences.

## HTTP and local runs

An authorized service can supply `remember` to [POST /query](api.md).
The write is personal to the supplied team and user.

```json
{
  "prompt": "Summarize these operating notes.",
  "team_id": "example-team",
  "user_id": "example-user",
  "remember": "Prefer a one-paragraph summary."
}
```

A successful write survives a later run failure. If storage is unavailable, the
request returns 503 before execution. Supplying `channel_id` adds the matching
channel's preferences to an ordinary request. Omitted team and user IDs each
default to `__local__`. One-off CLI tasks use that local context.

**Treat API access as operator access.** The server trusts the caller to choose
these IDs. They are lookup keys, with no Slack identity check at the HTTP boundary.
Restrict the server key, put an authenticated service in front of shared clients
or isolate deployments that need separate trust boundaries.

## Storage

`.sandstorm/memories.jsonl` is a local text file. Protect its directory and
backups on encrypted storage. The active store holds up to 10,000 entries.
Forgetting a preference rewrites the file atomically and leaves unrelated records
intact. On startup, Sandstorm honors legacy deletion markers and attempts to remove
the corresponding rows. Run one worker per store. The brain's separate SQLite
retention and uninstall cleanup apply only to learned knowledge.
