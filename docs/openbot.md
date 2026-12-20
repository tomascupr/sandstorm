# Connect OpenBot over AG-UI

Use Sandstorm as a **text-only agent** in OpenBot or another [AG-UI 1.0 client](https://docs.ag-ui.com/spec/1.0). Each turn streams a reply from a new E2B sandbox. The client supplies the conversation on each request. Use the [Slack app](slack.md) for company knowledge, tools, approvals and files.

## Start the server

Set `E2B_API_KEY`, [model credentials](multi-llm.md) and a random `SANDSTORM_API_KEY` of at least 32 characters. From the repository root, run

```sh
uv run --locked --extra agui ds serve --host 127.0.0.1
```

The optional `agui` extra installs the [MIT AG-UI Python SDK](https://github.com/ag-ui-protocol/ag-ui/tree/main/sdks/python). Sandstorm needs no OpenBot installation to serve this endpoint.

**Protect the server key.** It also authorizes [other Sandstorm endpoints](api.md), including `/query` and `/runs`. For a shared deployment, use a dedicated instance or a TLS reverse proxy that exposes only `POST /ag-ui` and gives OpenBot a separate credential. Keep the upstream key on the server. With no server key, the adapter returns 503. With a missing or invalid bearer token, it returns 401.

## Connect a client

In OpenBot, choose **Bots → New Bot → Bring your own agent → An agent you already run**. Use an address the OpenBot server can reach, such as `https://agents.example.com/ag-ui`. Configure the Key so requests send `Authorization: Bearer <key>`. Keep the connection text-only. See [OpenBot’s connected agent guide](https://github.com/CopilotKit/OpenBot/blob/15adb74183b5605be75f019e93124f297f2470fb/docs/agent-frameworks.md#L18-L31).

For a local test with your server key exported in the shell, this request uses a real sandbox and model.

```sh
curl -N http://127.0.0.1:8000/ag-ui \
  -H "Authorization: Bearer $SANDSTORM_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: text/event-stream" \
  --data '{"threadId":"demo","runId":"demo-1","messages":[{"id":"u1","role":"user","content":"Draft a two-sentence launch update."}]}'
```

For an offline check with a simulated sandbox, run `uv run --locked --extra dev --extra agui pytest -q tests/test_ag_ui.py`.

## Contract and limits

- Supply an AG-UI `RunAgentInput` up to 1 MiB. `threadId` and `runId` each allow 1–256 characters. The final message must be a nonempty user string or a list of text parts. The adapter considers the last 32 messages and keeps up to 32,000 characters of complete user and assistant turns, newest first when choosing what fits.
- The adapter ignores client-supplied system and developer roles, tools, tool results, state, context, private reasoning and forwarded properties. It grants no access to Slack, project memory, agents, skills, MCP or files. It rejects interrupt resumes. Server configuration chooses the model and timeout, with a default of 300 seconds.
- Responses use Server-Sent Events. Expect `RUN_STARTED`, a text message with start, content and end events, then `RUN_FINISHED` or `RUN_ERROR`. A clean cancellation has a cancelled outcome. Idle streams send comments every 15 seconds. Disconnect to stop the active request.
- IDs correlate events. Reusing an ID starts a fresh request and may incur more charges. Sandstorm stores no AG-UI transcript or replay entry. OpenBot, E2B and the model provider have their own data policies. Only send text those services may process.
