# Configuration

Sandstorm reads `sandstorm.json` and `.env` from the directory where you
start `ds`. Keep credentials in the environment or an uncommitted `.env`.
Explicit process variables take precedence. Start with
[.env.example](../.env.example) and choose [one model provider](#providers).

## `sandstorm.json`

This example lets the agent inspect uploaded files and summarize them.

```json
{
  "system_prompt": "Summarize the supplied records. Cite filenames for every finding.",
  "system_prompt_append": "Flag missing evidence and suggest the next check.",
  "model": "sonnet",
  "max_turns": 8,
  "timeout": 180,
  "allowed_tools": ["Read", "Glob", "Grep"]
}
```

[API requests](api.md#post-query) can override the model, turn limit,
sandbox timeout, tools and output format. `max_turns` must be at least 1.
`timeout` accepts 5 to 3,600 seconds and defaults to 300. Set
`max_budget_usd` and `include_partial_messages` in the request body.

`system_prompt` accepts a string or the SDK's preset object.
`system_prompt_append` adds project instructions after the base prompt.
See [memory](memory.md) for what else the agent sees.

## Runtime provider

E2B is the only sandbox provider. Omitting `runtime` is equivalent to
`{"runtime": {"provider": "e2b"}}`. Set `E2B_API_KEY` for sandbox access.
The model provider is configured independently.

This checkout requires Python 3.11+ and E2B 2.68+ on the 2.x line. The
[dependency manifest](../pyproject.toml) defines optional extras and
[uv.lock](../uv.lock) pins the tested Python stack. The [sandbox
runner](../src/sandstorm/sandbox.py) checks for
`@anthropic-ai/claude-agent-sdk@0.3.353` on new and reconnected sandboxes
and repairs missing, damaged or out-of-date native executables.

Export `SANDSTORM_TEMPLATE` before startup to choose your own E2B template.
If the requested template is missing, Sandstorm tries `claude-code`. To
preinstall document tools and project skills, run
`uv run --locked python build_template.py` from this repository and use the
template name it prints. Building a template uses E2B credits.

## Tool access

Choose an explicit `allowed_tools` list for a shared deployment. An API
request can replace the project list, so restrict the API to trusted callers.
A malformed list or a broken channel permission setting stops configuration
loading. An empty list is a valid way to disable tools.

| Effective setting | Runner behavior |
| --- | --- |
| Omitted | Autonomous execution in the sandbox with SDK `bypassPermissions` and configured MCP servers |
| `[]` | Empty built-in tool inventory, no MCP servers and no Skill tool |
| Nonempty list | Select named built-ins, pass approval rules to the SDK and deny calls that would otherwise prompt with `dontAsk` |

For example, `["Read", "Bash(git status)", "mcp__linear__get_issue"]`
enables Read and Bash, preapproves the specified Bash command and permits
the named Linear tool. Use `mcp__linear__*` only when every tool on that
server is appropriate. Sandstorm filters MCP servers and checks individual
MCP calls. Review the [runner](../src/sandstorm/runner.mjs) and
[SDK permission rules](https://code.claude.com/docs/en/agent-sdk/permissions)
before granting broad tools such as Bash.

## Slack and triggers

```json
{
  "channels": {
    "C123": {
      "starter": "support-triage",
      "model": "sonnet",
      "allowed_tools": ["Read", "Glob", "Grep"]
    }
  }
}
```

Replace `C123` with the Slack channel ID. The starter provides instructions
and defaults without installing new MCP servers. Unless the channel sets
its own tool list, the starter can narrow the project list. An explicit
channel list replaces both. Ordinary Slack runs enable partial messages
and disable project structured output. Turns that use transient Slack
search results disable partial messages and tools.

Use `SANDSTORM_SLACK_APPROVAL_TOOLS` for one-time decisions on selected
Slack tool calls, for example `Bash,mcp__linear__*`. Approval still requires
the selected tool to be available. This control only applies to Slack runs.
See [Slack setup](slack.md) for the manifest, search and approvals, and
[triggers](triggers.md) for the `triggers` array.

## Structured output

Use [JSON Schema output](https://code.claude.com/docs/en/agent-sdk/structured-outputs)
for programmatic consumers. Read `structured_output` from a successful
`result`. Passing `"output_format": {}` in a request disables the project
schema for that run.

```json
{
  "output_format": {
    "type": "json_schema",
    "schema": {
      "type": "object",
      "properties": {"summary": {"type": "string"}},
      "required": ["summary"],
      "additionalProperties": false
    }
  }
}
```

## Sub-agents

Define [specialists](https://code.claude.com/docs/en/agent-sdk/subagents)
by name and include `Agent` in the parent tool list. The request merges
`extra_agents` by name before filtering with `allowed_agents`.

```json
{
  "allowed_tools": ["Agent", "Read", "Glob"],
  "agents": {
    "reviewer": {
      "description": "Check the summary against the source documents.",
      "prompt": "Identify each unsupported claim and name the relevant file.",
      "tools": ["Read", "Glob"]
    }
  }
}
```

## Skills

Set `skills_dir` to a directory of [skill folders](https://code.claude.com/docs/en/agent-sdk/skills).
Each folder needs a UTF-8 `SKILL.md`. Inline `extra_skills` replace matching
names before `allowed_skills` filters the uploaded set.

Set `template_skills: true` only if the selected template already contains
the disk skills. Sandstorm skips uploading those copies, and the request
filter cannot remove skills baked into the image. When skills are available,
Sandstorm adds `Skill` to a nonempty project tool list for ordinary API
runs. Include it explicitly in request and Slack tool lists.

## MCP servers

Run `ds add --list` to see bundled integrations. For example, `ds add linear`
writes a server entry in `mcp_servers` and updates `.env` and `.env.example`.
For a new server, the installer adds its default rules to an existing
`allowed_tools` list unless it already contains rules for that server.
Review them before use. Reinstalling a server preserves existing tool
restrictions, even when you replace the server definition with `--force`.

New installs of `ds add linear` and `ds add github` connect to the official
[Linear](https://linear.app/docs/mcp) and
[GitHub](https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md)
MCP servers over HTTP. They use `LINEAR_API_KEY` and `GITHUB_TOKEN` respectively.
Existing projects keep their configured endpoints. Before switching from
an older command-based server, review its replacement's tool names in the
project, channel rules and Slack approval settings. Use a credential with
only the permissions you need.

In any server setting, `${NAME}` requires an environment variable and
`${NAME:-default}` supplies a fallback for an unset variable. A bearer
authorization header of `Bearer ${NAME}` requires a nonempty token. With
`Bearer ${NAME:-}`, Sandstorm skips the server entirely if the token is
missing or blank. The request's
`allowed_mcp_servers` selects which definitions get resolved. The
[tool list](#tool-access) separately controls which calls can run.
See [custom MCP servers](custom-mcps.md) for manual setup.

## Providers

| Provider | Environment variables |
| --- | --- |
| Anthropic | `ANTHROPIC_API_KEY` |
| [OpenRouter](openrouter.md) | `OPENROUTER_API_KEY` and an alias such as `ANTHROPIC_DEFAULT_SONNET_MODEL` mapped to your chosen model ID. Use `ANTHROPIC_BASE_URL=https://openrouter.ai/api` to select it explicitly |
| [Google Vertex AI](https://code.claude.com/docs/en/google-vertex-ai) | `CLAUDE_CODE_USE_VERTEX=1`, `CLOUD_ML_REGION`, `ANTHROPIC_VERTEX_PROJECT_ID`, `GOOGLE_APPLICATION_CREDENTIALS` pointing to the service-account JSON file |
| [Amazon Bedrock](https://code.claude.com/docs/en/amazon-bedrock) | `CLAUDE_CODE_USE_BEDROCK=1`, `AWS_REGION`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, and `AWS_SESSION_TOKEN` for temporary credentials |
| [Microsoft Foundry](https://code.claude.com/docs/en/microsoft-foundry) | `CLAUDE_CODE_USE_FOUNDRY=1`, `ANTHROPIC_FOUNDRY_RESOURCE` or `ANTHROPIC_FOUNDRY_BASE_URL`, and `ANTHROPIC_FOUNDRY_API_KEY` or `ANTHROPIC_FOUNDRY_AUTH_TOKEN` |
| Anthropic-compatible endpoint | `ANTHROPIC_BASE_URL` and a dedicated `ANTHROPIC_AUTH_TOKEN` |

Use `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL`
and `ANTHROPIC_DEFAULT_HAIKU_MODEL` to map aliases to deployed model IDs.
Model support for tool use, streaming and structured output varies by provider.
See [provider selection](multi-llm.md) for credential precedence and alternatives.

## Webhooks

Set `webhook_url` to your public HTTPS base URL or the full
`/webhooks/e2b` URL. With an E2B key, `ds serve` attempts to register
lifecycle notifications on startup and remove the registration on shutdown.
Set `SANDSTORM_WEBHOOK_SECRET` to verify signatures across restarts. Automatic
registration generates a process-local secret if you omit it.

Automatic cleanup uses the original project and endpoint even if you change
`.env` while the server is running. After a crash or a key rotation, run
`ds webhook list` against the original E2B project to check for a leftover
registration. Remove only the obsolete ID with `ds webhook delete ID`.

To check a receiver without starting a sandbox, send a [local test
event](api.md#post-webhookse2b). These notifications record sandbox activity.
To start an agent from an incoming event, configure a [trigger](triggers.md).
