# API reference

Start the local server from a [configured project](configuration.md) with
`uv run --locked ds serve --host 127.0.0.1 --port 8000`. The running server
exposes its schema at `/openapi.json` and interactive documentation at
`/docs`. See the [client examples](client.md) for Python and TypeScript.

## Authentication

Set `SANDSTORM_API_KEY` to a secret of at least 32 characters before startup
to require a bearer token on queries, history and cancellation. During
rotation, `SANDSTORM_API_KEY_PREVIOUS` accepts a second key of the same
minimum length. With no primary key, all three endpoints are open.

**Treat API callers as trusted operators.** One key grants access to the
shared run history and cancellation of any active run in that process.
Callers can also override tools, supply credentials and select memory IDs.
Use HTTPS and restrict network access for remote deployments.

## `POST /query`

Start a new run in a fresh sandbox. This example uses a configured server
and reads the API token from the calling shell. Omit the authorization
header for an open local server. Real runs consume provider and E2B credits.

```bash
curl --fail --no-buffer http://127.0.0.1:8000/query \
  -H "Authorization: Bearer $SANDSTORM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "Summarize notes.txt in one sentence.",
    "files": {"notes.txt": "We shipped 14 orders on Monday and 17 on Tuesday."},
    "allowed_tools": ["Read"],
    "allowed_mcp_servers": [],
    "include_partial_messages": true,
    "output_format": {}
  }'
```

Only `prompt` is required in the body when the server has [provider
credentials](configuration.md#providers). Missing or rejected bearer credentials
return HTTP 401 when auth is enabled.

Invalid input returns HTTP 422 before execution. Each item in `detail` contains
the field location (`loc`), a correction hint (`msg`) and an error code (`type`).
For example, `["body", "timeout"]` points to the timeout in your request.
The response omits submitted values, file names and custom agent or skill names.

| Field | Type | Behavior |
| --- | --- | --- |
| `prompt` | string | 1 to 1,000,000 characters |
| `model` | string | Override the project model |
| `max_turns` | integer | At least 1. Omit to use the project or SDK default |
| `timeout` | integer | 5 to 3,600 seconds, defaulting to project timeout or 300 |
| `max_budget_usd` | number | Use a positive, finite amount for the SDK model budget. E2B and third-party tools are billed separately |
| `files` | object | Distinct relative paths under `/home/user` mapped to text. At most 20 files and 10,000,000 UTF-8 bytes combined. A path cannot be both a file and a directory |
| `include_partial_messages` | boolean | Default `false`. Set `true` for incremental SDK events alongside full messages |
| `output_format` | object | Override [structured output](configuration.md#structured-output). An empty object disables it |
| `allowed_tools` | string array | Replace the project [tool list](configuration.md#tool-access). An empty list disables built-ins and MCP servers |
| `allowed_mcp_servers` | string array | Select project servers before resolving environment variables. An empty list skips all MCP configuration |
| `allowed_agents`, `allowed_skills` | string arrays | Select names after merging inline definitions. Skills baked into a template remain on disk |
| `extra_agents`, `extra_skills` | objects | Map names to agent definitions or UTF-8 skill markdown. Names accept letters, digits, underscores and hyphens |
| `team_id`, `user_id`, `channel_id` | strings | Select [memory](memory.md). Missing team and user IDs default to `__local__`. Channel memory requires a channel ID |
| `remember` | string | Store a personal memory before execution. A write failure returns 503 before starting. A saved memory persists even if the run fails |
| `resume`, `fork_session` | string, boolean | Low-level SDK options. Resuming requires a transcript in the sandbox. An HTTP request does not reconnect a previous run's sandbox |
| `anthropic_api_key`, `openrouter_api_key`, `e2b_api_key` | strings | Override individual provider keys. Configure endpoint and cloud-provider settings on the server |

## SSE events

An HTTP 200 opens a `text/event-stream` response. Parse each SSE `data`
payload as a JSON object and dispatch on its `type`. A blank line ends an
event. Ignore keepalive comments and tolerate unfamiliar SDK events.

| Type | Meaning |
| --- | --- |
| `system` | The `init` subtype identifies the SDK session, model and tools |
| `assistant` | Completed text blocks and tool requests in `message.content` |
| `stream_event` | Optional [incremental events](https://code.claude.com/docs/en/agent-sdk/streaming-output). For text, look for `event.type == "content_block_delta"` and `event.delta.type == "text_delta"` |
| `user` | Includes tool results |
| `warning`, `stderr` | Diagnostic messages |
| `result` | SDK outcome, usually with `num_turns`, `total_cost_usd` and optional `structured_output` |
| `file` | Generated artifact with `name`, `relative_path`, `path`, byte `size` and base64 `data` |
| `error` | Execution failure or cancellation, with an `error` message |

**Read the entire stream.** File events can follow a successful result.
Extraction is best effort, up to 10 output files, 25 MiB each and 50 MiB
total before encoding. Inputs and hidden paths are excluded. Check that the
files you need actually arrived.

Treat an `error` event, a missing result, a truthy `result.is_error`, or a
failed result subtype as failure. The [SDK](https://code.claude.com/docs/en/agent-sdk/agent-loop)
can return `subtype: "success"` with `is_error: true`. Sandstorm also accepts
`end_turn` and a missing subtype for compatibility. Turn or budget exhaustion
produces `error_max_turns` or `error_max_budget_usd`. Check the run history
before repeating work after a broken connection.

## Run history in the browser

Open [the dashboard](http://127.0.0.1:8000/) on a local server. On a remote
server, use HTTPS. With API auth enabled, enter a server key to unlock the
latest 200 runs. The page keeps the key in memory. **Lock** clears the screen
and key. Anyone with the key can see runs across users and invoke the API.

Select an outcome or source, then search by the first 100 characters of a
prompt, ID or model name. The total
includes only the reported model costs for visible rows. Open a request to
inspect an error, copy its ID or stop an active run. Stopping asks the worker
to cancel. It cannot undo completed actions. Auto-refresh pauses while you
read the details and while the tab is hidden.

![Run history with six fictional requests across Slack, API and triggers](assets/run-history.png)

## `GET /runs`

Returns a JSON array, newest first. `limit` defaults to 50 and accepts 1 to
1,000. The process holds up to 200 recent runs by default. Each has an
`id`, a `status` of `running`, `completed` or `error`, and available timing,
model, cost and file-count metadata. Protect responses and the local store,
which can contain full prompts and [replay data](replay.md).

Use `view=summary` for monitoring. It returns a prompt preview of up to
100 characters, an origin (`slack`, `trigger` or `api`), outcome, feedback
and usage. It omits replay files, full inputs and Slack routing identifiers.
Previews and errors can still contain private text. The default `view=full`
preserves the existing response. Both views use the same authentication.

```bash
curl --fail 'http://127.0.0.1:8000/runs?limit=5&view=summary' \
  -H "Authorization: Bearer $SANDSTORM_API_KEY"
```

## `POST /runs/{run_id}/cancel`

Use an `id` from `GET /runs`. The SDK `session_id` serves a different purpose.
Cancellation is process-local, so direct the request to the worker running
the job. HTTP 200 with `{"status":"cancelling","run_id":"..."}` acknowledges
the request. Check history for the final outcome. HTTP 404 means unknown ID.
HTTP 409 means the run has finished or has no active cancellation signal.

```bash
curl --fail -X POST "http://127.0.0.1:8000/runs/$RUN_ID/cancel" \
  -H "Authorization: Bearer $SANDSTORM_API_KEY"
```

## `GET /health`

Public. Returns `status` and the installed package `version`. Add `?deep=true`
to check for the presence of the Anthropic and E2B keys and test the E2B API
endpoint selected by the installed SDK. An unreachable E2B API sets `status`
to `degraded` while HTTP status stays 200. A missing Anthropic key is normal
with other providers. Run `ds doctor` to check the selected provider's
configuration, E2B access and direct Anthropic credentials when applicable.

## `POST /webhooks/e2b`

Records [E2B sandbox lifecycle notifications](https://docs.e2b.dev/sandbox/lifecycle-events-webhooks).
Set `SANDSTORM_WEBHOOK_SECRET`
or use [automatic registration](configuration.md#webhooks). When a secret
is set, the handler verifies the `e2b-signature` header and returns HTTP
401 for a bad signature. Without a secret the endpoint accepts unsigned
requests. Invalid JSON or a missing event type or sandbox ID returns HTTP 400.
Run `ds webhook test http://127.0.0.1:8000/webhooks/e2b` with the same secret
as the server to send a local test event. This does not start a sandbox.

## Event endpoints

- [`POST /ag-ui`](openbot.md) streams isolated text replies for clients such as
  OpenBot. Install the `agui` extra and set a server key. It is included in
  the Docker image.
- `POST /slack/events` receives [Slack](slack.md) events, commands and
  interactions. The Slack extra, bot token and signing secret are required.
- [Webhook triggers](triggers.md) use their configured paths and secrets.
