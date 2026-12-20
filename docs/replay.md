# Replay

`ds replay` sends a recorded prompt to a **fresh sandbox**. Use it to compare
models or test a change to your project. Each replay uses the current
provider credentials and incurs a new model and sandbox charge. It cannot
restore the previous transcript, sandbox filesystem or live external state.

## Try it

Run these commands from the checkout where you started the server. Use an
ID from [`GET /runs`](api.md#get-runs), or list the latest local records
without printing their prompts.

```bash
uv run --locked python -c 'from sandstorm.store import run_store
for run in run_store.list(limit=5):
    print(run["id"], run["status"], run["started_at"])'
```

Set `RUN_ID` to a finished run from that list. This example compares the
original with a run on Haiku, with tools disabled.

```bash
uv run --locked ds replay "$RUN_ID" --model haiku --budget 0.10 --output comparison.md
```

On success, the Markdown report compares model, reported cost, turns and
elapsed time. Without `--output` the report goes to stderr. Use
`--json-output` for JSON events on stdout. A failed or incomplete run exits
nonzero without a report.

The original budget does not carry over. Set `--budget` to a positive,
finite amount in USD for the new model run. E2B and external tool charges
are separate.

## What carries forward

Replays use the current [project configuration](configuration.md) and
exclude Sandstorm memory. The `--model` option overrides the saved model.

| Recorded run | Replay input |
| --- | --- |
| HTTP query | Saved prompt, available model and turn or timeout settings, and saved text file contents |
| Trigger | The recorded rendered prompt, without another webhook delivery or scheduled event |
| Slack | Only the requester's recorded prompt and available model or run limits. No thread messages, attachments, Slack memory, search results or previous approvals |

**All replays start with tools disabled.** For HTTP and trigger records,
use `--allowed-tools` to grant exact rules permitted by both the recorded
and current project lists, when those lists exist. For example, to inspect
a saved text upload from an HTTP run that allowed `Read`, run
`uv run --locked ds replay "$RUN_ID" --allowed-tools Read`. A tool that can
write to an external system can repeat a real action.

Slack replays cannot enable tools or MCP servers. The CLI never posts the
replay back to the thread. Ask for a new run in Slack when a task depends on
thread history or requires an approval. Older Slack records that could
contain reconstructed context or attachment contents are ineligible.

## Storage

The local run store uses `.sandstorm/runs.jsonl` and keeps up to 200 recent
runs in memory by default. A remote server's ID alone is insufficient.
Missing prompts and running jobs cannot be replayed. Standalone CLI queries
and replays do not create new history entries.

Protect the storage directory. HTTP records can contain full prompts and
uploaded text, even though provider keys and MCP server definitions are
excluded from configuration snapshots.
