import json
import os
import re
from pathlib import Path
from posixpath import normpath

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Shared pattern for validating skill and agent names
NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")
WINDOWS_DRIVE_ABS_PATH_PATTERN = re.compile(r"^[a-zA-Z]:[\\/]")

PROVIDER_TOGGLE_KEYS = (
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
)


def _runtime_provider_from_config_file() -> str:
    """Read runtime.provider from sandstorm.json without importing config (cycle)."""
    try:
        raw = json.loads((Path.cwd() / "sandstorm.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "e2b"
    runtime = raw.get("runtime") if isinstance(raw, dict) else None
    provider = runtime.get("provider") if isinstance(runtime, dict) else None
    return provider if isinstance(provider, str) else "e2b"


class QueryRequest(BaseModel):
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
    floo_api_key: str | None = Field(
        None,
        description="Floo API key for runtime.provider='floo'. "
        "Falls back to FLOO_API_KEY (or FLOO_KEY) env var.",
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

    # Agent SDK session controls — enables ds replay and Slack thread resume
    resume: str | None = Field(
        default=None,
        description=(
            "Agent SDK session ID to resume. Combined with fork_session, lets `ds replay`"
            " branch a prior session with a new model/config while preserving its transcript."
        ),
    )
    fork_session: bool | None = Field(
        default=None,
        description="When resuming a session, fork into a new branch instead of continuing.",
    )
    max_budget_usd: float | None = Field(
        default=None,
        ge=0.0,
        description="Hard cap on run cost in USD. Passed as maxBudgetUsd to the Agent SDK.",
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
            " Runs in a channel see team + channel + user memories concatenated."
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
        if len(v) > 20:
            raise ValueError(f"Too many files: {len(v)} (max 20)")
        total_size = sum(len(content.encode()) for content in v.values())
        if total_size > 10_000_000:  # 10MB
            raise ValueError(f"Total file size {total_size:,} bytes exceeds 10MB limit")
        safe = {}
        for path, content in v.items():
            if path.startswith(("/", "\\")) or WINDOWS_DRIVE_ABS_PATH_PATTERN.match(path):
                raise ValueError(f"Absolute paths are not allowed: {path}")

            normalized = normpath(path).lstrip("/")
            if not normalized or normalized.startswith("..") or normalized == ".":
                raise ValueError(f"Path traversal not allowed: {path}")
            safe[normalized] = content
        return safe

    @model_validator(mode="after")
    def resolve_api_keys(self):
        """Fall back to env vars if keys not provided in request body."""
        if not self.anthropic_api_key:
            self.anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not self.openrouter_api_key:
            self.openrouter_api_key = os.environ.get("OPENROUTER_API_KEY")
        if not self.e2b_api_key:
            self.e2b_api_key = os.environ.get("E2B_API_KEY")
        if not self.floo_api_key:
            self.floo_api_key = os.environ.get("FLOO_API_KEY") or os.environ.get("FLOO_KEY")

        uses_alternate_provider = any(os.environ.get(k) for k in PROVIDER_TOGGLE_KEYS)
        uses_custom_base_url = bool(os.environ.get("ANTHROPIC_BASE_URL"))
        has_any_auth = self.anthropic_api_key or uses_alternate_provider or uses_custom_base_url
        if not has_any_auth:
            raise ValueError(
                "anthropic_api_key is required — pass it in the request body "
                "or set ANTHROPIC_API_KEY in the environment"
            )
        if _runtime_provider_from_config_file() == "floo":
            if not self.floo_api_key:
                raise ValueError(
                    "floo_api_key is required when runtime.provider is 'floo' — "
                    "pass it in the request body or set FLOO_API_KEY in the environment"
                )
        elif not self.e2b_api_key:
            raise ValueError(
                "e2b_api_key is required — pass it in the request body "
                "or set E2B_API_KEY in the environment"
            )
        return self
