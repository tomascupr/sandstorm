import os
import re
from collections.abc import Mapping
from posixpath import normpath
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

if TYPE_CHECKING:
    from .memory import Memory

# Shared pattern for validating skill and agent names
NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")
WINDOWS_DRIVE_ABS_PATH_PATTERN = re.compile(r"^[a-zA-Z]:[\\/]")
MAX_INPUT_FILES = 20
MAX_TEXT_BYTES = 10_000_000

PROVIDER_TOGGLE_KEYS = (
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
)


class QueryRequest(BaseModel):
    # Internal delivery context. These are never read from a public HTTP payload.
    # None requests the normal API lookup. An empty tuple explicitly disables it.
    _memories: "tuple[Memory, ...] | None" = PrivateAttr(default=None)
    _channel_instructions: str = PrivateAttr(default="")

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "prompt": "Compare two pricing pages and summarize the main differences",
                    "model": "sonnet",
                    "timeout": 300,
                }
            ]
        }
    )

    prompt: str = Field(
        ...,
        min_length=1,
        max_length=1_000_000,
        description="The task for the agent to execute.",
    )
    anthropic_api_key: str | None = Field(
        None, description="Anthropic API key. Falls back to ANTHROPIC_API_KEY env var."
    )
    e2b_api_key: str | None = Field(
        None, description="E2B sandbox API key. Falls back to E2B_API_KEY env var."
    )
    openrouter_api_key: str | None = Field(
        None,
        description="OpenRouter API key. Falls back to OPENROUTER_API_KEY env var.",
    )
    model: str | None = Field(
        None,
        min_length=1,
        description="Model override (e.g. 'sonnet', 'opus'). Overrides sandstorm.json.",
    )
    max_turns: int | None = Field(
        None,
        ge=1,
        description="Max conversation turns (must be >= 1). Overrides sandstorm.json.",
    )
    output_format: dict | None = Field(
        default=None,
        description="Output format override. Overrides sandstorm.json. "
        'Example: {"type": "json_schema", "schema": {...}}.',
    )
    timeout: int | None = Field(
        default=None,
        ge=5,
        le=3600,
        description="Sandbox timeout in seconds (5-3600). None = use sandstorm.json or 300.",
    )
    files: dict[str, str] | None = Field(
        None,
        description="Files to upload to the sandbox. Keys are relative paths under /home/user/.",
    )

    # Whitelists (select subset from sandstorm.json by name)
    allowed_mcp_servers: list[str] | None = Field(
        default=None,
        description="Whitelist MCP servers by name (subset of sandstorm.json). None = use all.",
    )
    allowed_skills: list[str] | None = Field(
        default=None,
        description=(
            "Whitelist skills by name (subset of skills_dir + extra_skills)."
            " None = use all. Note: template_skills are baked into the sandbox"
            " image and always available regardless of this whitelist."
        ),
    )
    allowed_tools: list[str] | None = Field(
        default=None,
        description="Override allowed_tools from sandstorm.json. None = use config value.",
    )
    allowed_agents: list[str] | None = Field(
        default=None,
        description="Whitelist agents by name (subset of sandstorm.json). None = use all.",
    )

    # Streaming and continuation of a session in its original sandbox.
    include_partial_messages: bool = Field(
        default=False,
        description="Include incremental SDK stream_event deltas alongside complete messages.",
    )
    resume: str | None = Field(
        default=None,
        description=(
            "Agent SDK session ID. Requires a transcript in the same execution environment. "
            "A new HTTP query or CLI replay starts in a fresh sandbox."
        ),
    )
    fork_session: bool | None = Field(
        default=None,
        description="When resuming a session, fork into a new branch instead of continuing.",
    )
    max_budget_usd: float | None = Field(
        default=None,
        ge=0.0,
        allow_inf_nan=False,
        description="Agent SDK model spending limit in USD. Excludes sandbox and tool costs.",
    )

    # User memory (context injection — not a tool the agent decides to call)
    team_id: str | None = Field(
        default=None,
        description=(
            "Scope for memory lookup/write. Slack workspaces pass their team_id;"
            " CLI/HTTP runs default to '__local__' when omitted."
        ),
    )
    user_id: str | None = Field(
        default=None,
        description="Scope for memory lookup/write. Defaults to '__local__'.",
    )
    channel_id: str | None = Field(
        default=None,
        description=(
            "Optional Slack channel ID for channel-scoped memory visibility."
            " Slack limits personal memories to direct messages."
        ),
    )
    remember: str | None = Field(
        default=None,
        description=(
            "Optional memory text to persist for (team_id, user_id) before the run."
            " Also available via Slack slash command /remember."
        ),
    )

    # Extra inline definitions (merged before whitelisting)
    extra_agents: dict[str, dict] | None = Field(
        default=None,
        description=(
            "Extra agent definitions merged with config agents before"
            " whitelist is applied. Names must appear in allowed_agents"
            " when set. Inner dicts are passed through to the Claude"
            " Agent SDK without validation (the SDK defines the accepted"
            " agent schema: model, tools, instructions, etc.)."
        ),
    )
    extra_skills: dict[str, str] | None = Field(
        default=None,
        description=(
            "Extra skill definitions (name -> markdown content) merged with"
            " disk skills before whitelist is applied. Names must appear in"
            " skills whitelist when skills is set."
        ),
    )

    @field_validator("extra_agents")
    @classmethod
    def validate_extra_agent_names(cls, v: dict[str, dict] | None) -> dict[str, dict] | None:
        if v is None:
            return v
        for name in v:
            if not NAME_PATTERN.match(name):
                raise ValueError(f"Invalid agent name {name!r}: must match [a-zA-Z0-9_-]+")
        return v

    @field_validator("extra_skills")
    @classmethod
    def validate_extra_skill_names(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        for name in v:
            if not NAME_PATTERN.match(name):
                raise ValueError(f"Invalid skill name {name!r}: must match [a-zA-Z0-9_-]+")
        return v

    @field_validator("files")
    @classmethod
    def validate_file_paths(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        if v is None:
            return v
        if len(v) > MAX_INPUT_FILES:
            raise ValueError(f"Too many files: {len(v)} (max {MAX_INPUT_FILES})")
        total_size = sum(len(content.encode()) for content in v.values())
        if total_size > MAX_TEXT_BYTES:
            raise ValueError(f"Total file size {total_size:,} bytes exceeds 10MB limit")
        safe = {}
        for path, content in v.items():
            if path.startswith(("/", "\\")) or WINDOWS_DRIVE_ABS_PATH_PATTERN.match(path):
                raise ValueError(f"Absolute paths are not allowed: {path}")

            normalized = normpath(path).lstrip("/")
            if not normalized or normalized.startswith("..") or normalized == ".":
                raise ValueError(f"Path traversal not allowed: {path}")
            if normalized in safe or any(
                name.startswith(normalized + "/") or normalized.startswith(name + "/")
                for name in safe
            ):
                raise ValueError(f"Upload contains conflicting file paths near {path!r}.")
            safe[normalized] = content
        return safe

    # Keep the selected endpoint and credentials together for this turn,
    # even if a different request reloads .env while a sandbox starts.
    _provider_env: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def resolve_api_keys(self):
        """Resolve request overrides before falling back to project credentials."""
        provider, self._provider_env, missing = resolve_provider(
            self.anthropic_api_key, self.openrouter_api_key
        )
        if not self.anthropic_api_key:
            self.anthropic_api_key = self._provider_env.get("ANTHROPIC_API_KEY")
        if not self.openrouter_api_key:
            self.openrouter_api_key = os.environ.get("OPENROUTER_API_KEY")
        if not self.e2b_api_key:
            self.e2b_api_key = os.environ.get("E2B_API_KEY")

        # Cloud SDKs can also get credentials from their sandbox environment.
        if missing and provider in {"anthropic", "openrouter", "custom base URL"}:
            name = missing[0]
            raise ValueError(f"{name.lower()} is required for {provider}. Set {name}.")
        if not self.e2b_api_key:
            raise ValueError(
                "e2b_api_key is required — pass it in the request body "
                "or set E2B_API_KEY in the environment"
            )
        return self


def _provider_enabled(name: str, env: Mapping[str, str]) -> bool:
    value = env.get(name, "").strip().lower()
    if value in {"", "0", "false", "no", "off"}:
        return False
    if value in {"1", "true", "yes", "on"}:
        return True
    raise ValueError(f"Set {name} to 1 or 0.")


def resolve_provider(
    anthropic_key: str | None = None,
    openrouter_key: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, str], list[str]]:
    """Select one provider for a query, ds init or ds doctor, including missing settings."""
    if env is None:
        env = os.environ
    cloud = [name for name in PROVIDER_TOGGLE_KEYS if _provider_enabled(name, env)]
    if len(cloud) > 1:
        raise ValueError("Enable only one cloud provider at a time.")
    base = env.get("ANTHROPIC_BASE_URL", "").strip().rstrip("/")
    # With no fixed endpoint, a caller's OpenRouter key takes precedence
    # over a fallback Anthropic key. Two keys at the same level favor Anthropic.
    if not openrouter_key or base:
        anthropic_key = anthropic_key or env.get("ANTHROPIC_API_KEY")
    openrouter_key = openrouter_key or env.get("OPENROUTER_API_KEY")
    router = "https://openrouter.ai/api"
    values: dict[str, str] = dict.fromkeys(cloud, "1")
    if "CLAUDE_CODE_USE_VERTEX" in cloud:
        provider = "vertex"
        required = [
            "CLOUD_ML_REGION",
            "ANTHROPIC_VERTEX_PROJECT_ID",
            "GOOGLE_APPLICATION_CREDENTIALS",
        ]
    elif "CLAUDE_CODE_USE_BEDROCK" in cloud:
        provider = "bedrock"
        required = ["AWS_REGION"]
        if env.get("AWS_BEARER_TOKEN_BEDROCK"):
            required.append("AWS_BEARER_TOKEN_BEDROCK")
        else:
            required.extend(["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"])
            if token := env.get("AWS_SESSION_TOKEN"):
                values["AWS_SESSION_TOKEN"] = token
    elif "CLAUDE_CODE_USE_FOUNDRY" in cloud:
        provider = "foundry"
        resource = "ANTHROPIC_FOUNDRY_RESOURCE"
        key = "ANTHROPIC_FOUNDRY_API_KEY"
        if env.get("ANTHROPIC_FOUNDRY_BASE_URL"):
            resource = "ANTHROPIC_FOUNDRY_BASE_URL"
        elif not env.get(resource) and (legacy := env.get("AZURE_FOUNDRY_RESOURCE")):
            values[resource] = legacy
        if env.get("ANTHROPIC_FOUNDRY_AUTH_TOKEN"):
            key = "ANTHROPIC_FOUNDRY_AUTH_TOKEN"
        elif not env.get(key) and (legacy := env.get("AZURE_API_KEY")):
            values[key] = legacy
        required = [resource, key]
    elif base in {router, f"{router}/v1"} or (not base and openrouter_key and not anthropic_key):
        provider = "openrouter"
        values["ANTHROPIC_BASE_URL"] = router
        if openrouter_key:
            values["OPENROUTER_API_KEY"] = openrouter_key
        required = ["OPENROUTER_API_KEY"]
        if not openrouter_key and env.get("ANTHROPIC_AUTH_TOKEN"):
            required = ["ANTHROPIC_AUTH_TOKEN"]
    elif base and base != "https://api.anthropic.com":
        provider = "custom base URL"
        values["ANTHROPIC_BASE_URL"] = base
        required = ["ANTHROPIC_AUTH_TOKEN"]
    else:
        provider = "anthropic"
        if anthropic_key:
            values["ANTHROPIC_API_KEY"] = anthropic_key
        required = ["ANTHROPIC_API_KEY"]

    for name in required:
        if value := env.get(name):
            values.setdefault(name, value)
    return provider, values, [name for name in required if not values.get(name)]
