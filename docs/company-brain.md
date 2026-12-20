# How Sandstorm builds your company brain

When someone writes “Jo owns the scanner test” in Slack, your next hire should
be able to find Jo without knowing which channel to search.

Sandstorm keeps a small index on your server. It learns from new posts in
internal public channels you invite it to, even when nobody mentions the bot.
When you ask a question, Sandstorm goes back to Slack to check the original
messages and your access to them. You can follow the links in the answer,
and the author or an admin can correct or forget an entry.

## Walk through a decision

Try this with a [test app](slack.md#install-a-test-app) in an approved internal
public channel. You can also [read the sample report](../examples/company-agent/rollout-check.md)
without installing anything.

### The launch decision

Post this fictional decision as a new message from your own account, without
mentioning Sandstorm.

> Decision: Pilot pickup lockers at North depot for 20 customers on 18 May 2027.
> Jo owns the scanner test due 14 May. Launch requires a passing test and Support
> approval. Eli suggested covering support on 17 May.

Open **Home → Browse knowledge** or run `/brain lockers`. Look for a link to
your post and a decision ID. Only you see the results. Choose **DM me a plan**.
Check that Jo owns the test and Eli's suggestion is still open.

### The scanner update

In the example, Jo replies to the decision on 14 May. Post this reply in the
original thread to try it yourself.

> I ran all 20 test scans and they passed.

Run `/brain lockers` again and choose **DM me a progress check**. The reply
should credit the person who posted the update. The test passed. The thread
still has no evidence of Support approval. Open both citations to check.

### Try a different outcome

Have a teammate playing Support reply **Support approves the 18 May
pilot at North depot.** Repeat the check. Both launch conditions now have
evidence. The new reply should appear in the citations.

Try **Correct** to change the pilot size or **Forget** to remove the entry.
Only the original author and workspace admins or owners with verified access
can do this. Ask again in a fresh DM to see what changed.

You can also send `Plan ID` or `Check ID` in a DM or the decision's source channel.
Replace `ID` with the 12-character ID from `/brain`. A check uses up to four recent
eligible human updates from the original thread. It runs when requested. A missing
reply leaves the requirement open. A truncated page can prevent verification.

For a file the team can use, try the [rollout skill](../examples/company-agent/README.md).
Its clipboard reaction starts a separate task in the original thread. You choose
when to start a task and which tool calls need [approval](slack.md#approve-selected-tools).

## Three sources, three boundaries

| Source | When it is read | What Sandstorm keeps |
| --- | --- | --- |
| Active thread and its files | A mention, DM or configured reaction starts work. The bot uses the thread it can read and the current request. | Ordinary work can retain a paused E2B sandbox for follow-ups. The run log includes the requester's prompt with limited redaction. |
| Company knowledge | Eligible human posts in internal public channels where the bot is a member. No historical sweep. | Source identifiers, author ID, edit version, category, up to six short topic words and any explicit correction. No automatic copy of the message body or attachment. |
| Live public search | Suitable questions and explicit `Search Slack:` requests, when Slack gives the current message an action token. | No search index, response, action token or result text in Sandstorm's local history. The search request itself can be part of the recorded user prompt. |

`/remember` stores a separate, explicit [preference](memory.md). Private notes,
channel preferences and team settings have different audiences.

### Who can see an answer?

- Full internal workspace members can browse knowledge after verification.
  Entries are bound to one workspace, including on Enterprise Grid. Sandstorm
  checks current bot membership and that the source channel is public, internal,
  active and unshared. A guest or external user does not receive local company
  knowledge. Missing proof of access hides the source.
- In a channel, Sandstorm uses matches from that channel for the shared answer.
  Related matches elsewhere go to the requester through a private, ephemeral
  Slack response. Slack may drop [ephemeral messages](https://docs.slack.dev/reference/methods/chat.postEphemeral/).
  In a DM, the requester can get a cited answer across eligible public sources.
- The brain skips DMs, private and shared channels, bot posts, mentions addressed
  to Sandstorm and attachment bodies. Public search requests only public messages
  that Slack exposes for the current requester. No personal Slack token is needed.
  Externally shared conversations stay on the active thread.
- People in the destination thread can read replies and files posted there.
  Ask in a DM when the answer belongs just to you.

### What gets verified?

A question such as **Who owns the locker pilot?** can use both local matches and
[Slack Real-time Search](https://docs.slack.dev/apis/web-api/real-time-search-api/).
The local index ranks topic overlap and the kind of answer requested, favoring
the current channel for shared replies. Slack handles its own search filters.
Sandstorm requests up to eight live hits and keeps up to five distinct sources per
audience. The bot fetches the original message and its permalink when using a
learned entry. A correction supersedes the original wording and is labeled.

The selected excerpts and current question go to a fresh, tool-free sandbox.
The model sees transient evidence including available display names. Sandstorm
disables SDK session persistence and prompt caching for this turn. It rechecks
evidence before releasing the answer, including repeating live search when used.
If the evidence changes or verification fails, the answer is withheld. The app
attaches numbered links from Slack. These prove where the evidence came from.
Open them to check the model's interpretation.

Explicit searches stay read-only. For ordinary questions with no matches, the bot
can continue with the thread and project tools. Task requests and turns with
downloaded files normally skip proactive search. Start a request with `Thread only:`
to skip lookup. This prefix does not switch off learning for other channel messages.

Slack limits [Real-time Search access](https://docs.slack.dev/apis/web-api/real-time-search-api/)
to eligible apps, including internal and Marketplace apps. The optional
`search:read.public` grant appears in both scope lists as required by
[Slack OAuth](https://docs.slack.dev/authentication/installing-with-oauth/#optional-scopes).
Semantic search requires a supported paid plan with AI search enabled. Availability
of this grant, a token for the current message and plan features can differ.
Review [Slack's rules on search data](https://docs.slack.dev/apis/web-api/real-time-search-api/#data-privacy)
with the team operating your model and sandbox. Use approved providers with
appropriate retention settings. Disable live search if your deployment cannot meet those rules.

## Correct, forget or stop learning

The buttons and slash commands use the same permission checks.

```text
/brain
/brain lockers
/brain correct ID The North depot pilot now covers 12 customers.
/brain forget ID
```

Corrections are workspace-visible, limited to 512 characters and stored as supplied.
Keep private information out. If a form refers to an older version, reopen the entry.
Editing the source message invalidates the old version. A fresh eligible edit can
replace it. Deletions, channel removal, archival or sharing revoke eligible entries
when the events arrive. Every read also checks current access.

**Forget** removes the entry and keeps a content-free fingerprint so a delayed event
or live search cannot restore it. This does not erase the original Slack post,
earlier replies, a copy already included in a file, run history or an existing
thread. A later question in that same thread can still see the conversation.
Remove the underlying content and any copies separately when necessary.

To stop automatic learning and browsing, set `SANDSTORM_SLACK_BRAIN=0` and
restart. Update the manifest with `--no-brain` and reinstall to stop public message
delivery. Disable search separately with `SANDSTORM_SLACK_SEARCH=0` and
`--no-search`. Turning off learning leaves existing records on disk. Live search
continues to honor previous forgets and hides raw hits with saved corrections.
Existing labels are not reclassified during an upgrade.

## Local rules and optional classification

The default uses local rules in English, Czech and German to identify explicit
decisions, owners, processes and facts. It skips likely questions, tentative claims
and common secret patterns. A short self-contained assertion works best.
Labels may contain sensitive topic words and people can phrase decisions in ways
the rules miss. Review [the synthetic examples](../tests/fixtures/brain_quality.json)
or run the [regression test](../tests/test_brain_quality.py) from a development checkout.

An operator can allow a second pass over shortlisted messages. This can incur
model charges and sends filtered candidate text to the configured endpoint.
The model selects a category and topic word positions or rejects the candidate.
It cannot write a new statement or start a tool. A provider outage leaves confident
local matches usable.

| Setting | Default and behavior |
| --- | --- |
| `SANDSTORM_BRAIN_DAILY_LIMIT` | `0` keeps classification local. A positive integer up to 100000 caps model attempts per workspace per UTC day. Reservations survive restarts. |
| `SANDSTORM_BRAIN_MODEL` | `claude-haiku-5-5`. The classifier needs [structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs). |
| `SANDSTORM_BRAIN_API_KEY` | Dedicated key. A direct Anthropic setup can use `ANTHROPIC_API_KEY` if no alternative provider or gateway settings are present. |
| `SANDSTORM_BRAIN_BASE_URL` | Optional HTTPS endpoint. Requires the dedicated key. Custom Anthropic headers disable the classifier. |

## Storage and removal

Protect `.sandstorm/brain.sqlite3` and its backups on an encrypted persistent volume.
SQLite file permissions are restricted to the service account. Content encryption
is the operator's responsibility. The store expires entries after 180 days on the
next database transaction. Explicit forget fingerprints last until workspace removal.
On receiving `app_uninstalled` the bot purges this workspace's brain, including those
fingerprints and budget counters.

Plan for missed uninstall events. Stop the service and remove the affected data
from local stores, backups, logs, sandboxes and external services under your
retention policy. The brain cleanup does not cover preferences or run history.
Follow [Slack's developer policy](https://docs.slack.dev/developer-policy/),
[agent data guidance](https://docs.slack.dev/concepts/agent-design/#data-retention)
and [API terms](https://slack.com/terms/api) before enabling the app.
