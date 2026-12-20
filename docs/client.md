# Python and TypeScript clients

Both clients send queries to a running [Sandstorm API](api.md). These
examples assume the server has model and sandbox credentials. Start the
server from this checkout for incremental events. The
[0.9.2 release](https://pypi.org/project/duvo-sandstorm/0.9.2/) includes
the Python client with the `client` extra and predates the server's
`include_partial_messages` option. The TypeScript client is private source
in this repository.

## Run the server

Configure [E2B and a model provider](configuration.md#providers) in your
project, then start the server. If authentication is on, export the same
`SANDSTORM_API_KEY` in the client shell. A real query uses paid services.

```bash
uv run --locked --extra client ds serve --host 127.0.0.1 --port 8000
```

## Python

Use Python 3.11 or later. From the repository root, save the following as
`example.py` and run `uv run --locked --extra client python example.py`.
For a separate project using the published release, add the dependency
with `uv add "duvo-sandstorm[client]"`. The checkout uses `httpx` and
`httpx-sse` versions from [uv.lock](../uv.lock).

```python
import asyncio
import os

from sandstorm import SandstormClient


async def main():
    async with SandstormClient(
        "http://127.0.0.1:8000",
        api_key=os.getenv("SANDSTORM_API_KEY"),
    ) as client:
        print(await client.health())
        result = None
        streamed = False
        async for message in client.query(
            "Explain why a leap year has an extra day in one sentence.",
            allowed_tools=[],
            allowed_mcp_servers=[],
            include_partial_messages=True,
            output_format={},
        ):
            if message.type == "stream_event":
                event = message.data["event"]
                delta = event.get("delta", {})
                if event["type"] == "content_block_delta" and delta.get("type") == "text_delta":
                    print(delta["text"], end="", flush=True)
                    streamed = True
            elif message.type == "error":
                raise RuntimeError(message.data.get("error", "Agent failed"))
            elif message.type == "result":
                result = message.data
            elif message.type == "file":
                print("Received", message.data["relative_path"])

        if result is None:
            raise RuntimeError("The stream ended without a result")
        if result.get("is_error") or result.get("subtype") not in (None, "success", "end_turn"):
            raise RuntimeError("The agent failed or reached a limit")
        print("" if streamed else result.get("result", ""))


asyncio.run(main())
```

- `async with` manages the HTTP connection. The constructor's `timeout`
  controls HTTP timeouts. Passing `timeout` to `query()` sets the sandbox limit.
- In this checkout, `query()` raises `httpx.HTTPStatusError` when the server
  rejects a request before streaming. Check `exc.response.status_code` in
  your exception handler. A task can still fail after streaming begins,
  so consume the stream through the last event and check the result.
- `message.data` contains the full parsed JSON object. If you prefer completed
  messages, omit `include_partial_messages` and read `message.text` for the
  concatenated assistant text blocks.
- `query()` forwards additional keyword arguments to
  [`POST /query`](api.md#post-query). For history and cancellation, use the
  [HTTP endpoints](api.md#get-runs) or the TypeScript client.

## TypeScript

From the repository root, use Node 24.11+ on the 24.x line or Node 26 for
development. The package pins pnpm. The build targets Node 18 or later.

```bash
cd clients/typescript
pnpm install --frozen-lockfile
pnpm check
SANDSTORM_URL=http://127.0.0.1:8000 node examples/chat.ts "Explain leap years in one sentence."
```

`pnpm check` builds and tests both ESM and CommonJS locally. The final
command sends a live query. The [TypeScript client guide](../clients/typescript/README.md)
covers `query()`, `health()`, `listRuns()`, `cancelRun()` and `AbortSignal`.

For both clients, read through the [end of the stream](api.md#sse-events)
to capture files after a successful result. When a connection drops, check
the run history before resubmitting a task that could change external data.
