# Sandstorm TypeScript client source

Use this private workspace client to stream [Sandstorm](../../README.md)
runs, list recent runs, request cancellation, and check server health. The built
ESM and CommonJS packages use native `fetch` and Web Streams on Node 18+ and
have no runtime dependencies.

## Local usage

For development, use Node 24.11+ on the 24.x line or Node 26 and pnpm.
The package pins the pnpm version. Run the checks without any API keys.

```bash
cd clients/typescript
pnpm install --frozen-lockfile
pnpm check
```

This checks TypeScript, builds both entry points and tests them against local
stream fixtures. Start `ds serve` in your configured Sandstorm project in a
second terminal, then run `node examples/chat.ts "your prompt here"` in
`clients/typescript` to send a real request using the project's tool settings.
The [CLI example](examples/chat.ts) reads `SANDSTORM_URL` (default
`http://localhost:8000`) and `SANDSTORM_API_KEY` from the environment.

## Quick start

From a TypeScript file inside `clients/typescript`, import the source directly.

```ts
import { SandstormClient } from "./src/index.ts";

const client = new SandstormClient({
  baseUrl: "http://localhost:8000",
  apiKey: process.env.SANDSTORM_API_KEY, // optional, only when server auth is on
});

let completed = false;
for await (const { json } of client.query({
  prompt: "Explain leap years in one sentence.",
  allowed_tools: [],
  allowed_mcp_servers: [],
  output_format: {},
})) {
  if (!json || typeof json !== "object") continue;
  const msg = json as { type?: string; subtype?: string; is_error?: boolean; result?: string };
  if (msg.type === "error") throw new Error("Run failed");
  if (msg.type !== "result") continue;
  if (msg.is_error || !["success", "end_turn"].includes(msg.subtype ?? "success")) {
    throw new Error("Run failed or reached a limit");
  }
  console.log(msg.result);
  completed = true;
}
if (!completed) throw new Error("Missing result");
```

## API

### `new SandstormClient(options)`

| Option    | Type                      | Required | Notes                                     |
| --------- | ------------------------- | -------- | ----------------------------------------- |
| `baseUrl` | `string`                  | yes      | e.g. `http://localhost:8000`              |
| `apiKey`  | `string`                  | no       | Sent as `Authorization: Bearer ...`       |
| `fetch`   | `typeof fetch`            | no       | Custom fetch impl (tests, custom agents)  |

### `client.query(request, { signal }?): AsyncIterable<SSEEvent>`

Streams `POST /query`. Each event has a raw `data` string, parsed `json`
(`null` for non-JSON data) and an optional `event` name. The client skips
keepalive comments. Set `include_partial_messages: true` to receive
`stream_event` deltas alongside complete messages. Render one or the other
to avoid duplicate text.

Check the result subtype and `is_error`, and handle `error` events. Keep
reading through the end of the stream to receive output files after the result.
The 34 MiB event limit accommodates a 25 MiB file encoded as base64.
See [SSE events](../../docs/api.md#sse-events) for the full contract.

Pass an `AbortSignal` to interrupt a pending fetch or break out of the loop to
close the response stream. Use `cancelRun` to explicitly stop a server run.

### `client.listRuns(limit?): Promise<Run[]>`

Returns the most recent runs, newest first. The default limit is 50. Accepted
limits range from 1 to 1000. Mirrors `GET /runs`.

### `client.cancelRun(runId): Promise<CancelResponse>`

Requests cancellation of a running job by its `Run.id` from `listRuns`.
`POST /runs/{run_id}/cancel` returns `{ status: "cancelling", run_id }`
when accepted. Unknown IDs and finished runs raise HTTP errors.

### `client.health(): Promise<HealthResponse>`

Mirrors `GET /health`.

## Types

The entry point exports `QueryRequest`, `Run`, `SSEEvent`, `CancelResponse`,
`HealthResponse` and `ClientOptions`.

## License

MIT
