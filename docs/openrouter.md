# OpenRouter

Sandstorm uses [OpenRouter's Anthropic Messages endpoint](https://openrouter.ai/docs/cookbook/coding-agents/claude-code-integration)
with the Claude Agent SDK. Choose a chat model that supports the features
your task needs. Tool use, streaming and structured output vary by model.

## Configure the server

Set these values in the project's `.env`, alongside `E2B_API_KEY`. Disable
any cloud provider flags first.

```bash
ANTHROPIC_BASE_URL=https://openrouter.ai/api
OPENROUTER_API_KEY=your-openrouter-key
ANTHROPIC_DEFAULT_SONNET_MODEL='~anthropic/claude-sonnet-latest'
```

The SDK appends `/v1/messages` to the base URL. Sandstorm also normalizes the
old OpenRouter `/api/v1` setting to `/api`. It passes the selected key to
the runner as `ANTHROPIC_AUTH_TOKEN` and clears `ANTHROPIC_API_KEY` for
that process.

An OpenRouter key on its own selects the same endpoint. Keep the explicit
base URL when direct Anthropic credentials are also present. See
[provider selection](multi-llm.md#how-sandstorm-selects-the-provider).

## Select a model

Use the alias you mapped in `.env` in [`sandstorm.json`](configuration.md)
or in an individual request.

```json
{
  "model": "sonnet",
  "allowed_tools": []
}
```

The example follows the current Sonnet release. Use a specific
[OpenRouter model ID](https://openrouter.ai/models) to keep comparisons
repeatable. For additional aliases, set `ANTHROPIC_DEFAULT_OPUS_MODEL` or
`ANTHROPIC_DEFAULT_HAIKU_MODEL`.

## Check the route

`uv run --locked ds doctor` checks the settings locally. To send a paid test
query from the checkout with the configuration above, run the following.

```bash
uv run --locked ds query "Reply with one sentence about leap years." --model sonnet --max-turns 1
```

Confirm the model and cost in [OpenRouter Activity](https://openrouter.ai/activity).
For a server already configured for OpenRouter, the `openrouter_api_key`
field on [`POST /query`](api.md#post-query) overrides its OpenRouter key
for that run. Use HTTPS for remote requests and keep keys out of logs.
