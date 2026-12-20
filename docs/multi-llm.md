# Model providers

The Claude Agent SDK runs inside E2B. Set `E2B_API_KEY` and choose one
model provider in the project's `.env` or process environment. Keep real
credentials out of [the template](../.env.example). Restart the server after
switching providers.

If you previously relied on the runner inheriting `LINEAR_API_KEY`, map it
explicitly in the Linear MCP server's `env`. The built-in Linear tool pack
already does this. Only enabled servers receive their configured credentials.

## How Sandstorm selects the provider

1. An enabled cloud option selects Vertex AI, Bedrock or Foundry. Enabling
   more than one returns a configuration error. Set a flag to `0` to disable it.
2. With no cloud option, `ANTHROPIC_BASE_URL` selects the endpoint.
3. With neither, an explicit [request](api.md#post-query) key takes priority
   over environment keys. At the same level, direct Anthropic takes priority
   over OpenRouter. An OpenRouter key alone selects its Messages endpoint.

Use `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL` and
`ANTHROPIC_DEFAULT_HAIKU_MODEL` to map the SDK aliases to model IDs available
in your account or region. See [OpenRouter](openrouter.md) for an example.

## Direct Anthropic

```bash
ANTHROPIC_API_KEY=your-anthropic-key
```

Leave cloud options and `ANTHROPIC_BASE_URL` unset for the default endpoint.

## Google Vertex AI

```bash
CLAUDE_CODE_USE_VERTEX=1
CLOUD_ML_REGION=global
ANTHROPIC_VERTEX_PROJECT_ID=your-gcp-project
GOOGLE_APPLICATION_CREDENTIALS=/absolute/path/to/service-account.json
```

The host reads the service account file for the turn and uploads it to the
sandbox. Choose a [Google Cloud region](https://code.claude.com/docs/en/google-vertex-ai)
that serves your model. Relative paths resolve from the project directory.

## Amazon Bedrock

```bash
CLAUDE_CODE_USE_BEDROCK=1
AWS_REGION=us-west-2
AWS_ACCESS_KEY_ID=your-access-key
AWS_SECRET_ACCESS_KEY=your-secret-key
```

Add `AWS_SESSION_TOKEN` for temporary credentials. If you have a
[Bedrock API key](https://code.claude.com/docs/en/amazon-bedrock), keep
`AWS_REGION` and set `AWS_BEARER_TOKEN_BEDROCK` in place of the access key
pair. When a Bedrock key is present, Sandstorm omits the AWS key pair and
session token from the runner.

## Microsoft Foundry

```bash
CLAUDE_CODE_USE_FOUNDRY=1
ANTHROPIC_FOUNDRY_RESOURCE=your-resource
ANTHROPIC_FOUNDRY_API_KEY=your-foundry-key
```

Use the [Foundry resource name](https://code.claude.com/docs/en/microsoft-foundry)
by itself. For a full endpoint use `ANTHROPIC_FOUNDRY_BASE_URL`, for example
`https://your-resource.services.ai.azure.com/anthropic`. A bearer token in
`ANTHROPIC_FOUNDRY_AUTH_TOKEN` takes priority over an API key. Model aliases
should match your deployment names.

Older projects can still use `AZURE_FOUNDRY_RESOURCE` and `AZURE_API_KEY`.
Sandstorm maps them to the SDK names. Current settings take priority.

## Custom gateway

```bash
ANTHROPIC_BASE_URL=https://gateway.example.com
ANTHROPIC_AUTH_TOKEN=your-gateway-token
```

The endpoint must be reachable from the sandbox and implement the
[Anthropic Messages protocol](https://code.claude.com/docs/en/llm-gateway-protocol).
The SDK appends `/v1/messages`. A gateway that only supports OpenAI Chat
Completions needs a translation layer.

**Migrating an existing gateway** requires a dedicated bearer credential in
`ANTHROPIC_AUTH_TOKEN`. Sandstorm no longer forwards a direct
`ANTHROPIC_API_KEY` or `OPENROUTER_API_KEY` to an unrelated host. If your
gateway previously accepted only `x-api-key`, configure it to accept bearer
authentication before switching.

## Verify the configuration

Run `uv run --locked ds doctor` from the checkout. It checks the selected
settings, tests E2B credentials and probes Anthropic's models endpoint for
direct Anthropic. Other providers get local configuration checks only.

To test a model end to end, use a minimal [API query](api.md#post-query)
with `"allowed_tools": []` and `"allowed_mcp_servers": []`. A real run
incurs sandbox and model charges. Check the [final result](api.md#sse-events)
and confirm the model in the provider's usage dashboard.
