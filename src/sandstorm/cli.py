"""CLI interface for Sandstorm — run the server or execute one-off queries."""

import asyncio
import json
import logging
import math
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import click
from dotenv import dotenv_values, set_key
from e2b import AuthenticationException, SandboxException
from pydantic import ValidationError

from sandstorm import _LOG_DATEFMT, _LOG_FORMAT, __version__
from sandstorm.config import _get_config_path
from sandstorm.config import load_project_dotenv as load_dotenv
from sandstorm.e2b_api import E2BApiError, webhook_request
from sandstorm.models import QueryRequest
from sandstorm.outcome import RunOutcome
from sandstorm.starter_catalog import (
    StarterDefinition,
    list_starters,
    resolve_starter,
    scaffold_files,
)
from sandstorm.toolpacks import (
    ToolpackDefinition,
    clone_mcp_server_config,
    list_toolpacks,
    resolve_toolpack,
)

_MODEL_OVERRIDE_ENV_KEYS = (
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
)


class _DefaultQueryGroup(click.Group):
    """Click group that treats unknown first arguments as query prompts."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            args.insert(0, "query")
        return super().parse_args(ctx, args)


def _cli_request(**kwargs) -> QueryRequest:
    """Keep prompts, file contents and provider keys out of validation errors."""
    try:
        return QueryRequest(**kwargs)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        messages = []
        for error in errors:
            path = ".".join(map(str, error["loc"]))
            messages.append(f"{path}: {error['msg']}" if path else error["msg"])
        raise click.ClickException("\n".join(messages)) from exc


def _print_event(event: dict | str) -> bool:
    """Render a human-facing event, keeping status messages on stderr."""
    if isinstance(event, str):
        event = RunOutcome().consume(event)
    event_type = event.get("type")
    printed_text = False

    if event_type == "assistant":
        message = event.get("message", {})
        for block in message.get("content", []):
            if block.get("type") == "text":
                click.echo(block["text"], nl=False)
                printed_text |= bool(block["text"])
            elif block.get("type") == "tool_use":
                click.echo(f"[tool: {block.get('name', 'unknown')}]", nl=False, err=True)

    elif event_type == "result":
        subtype = event.get("subtype", "unknown")
        num_turns = event.get("num_turns", "?")
        cost = event.get("total_cost_usd")
        if cost is None:
            cost = event.get("cost_usd")
        cost_str = f"${cost:.4f}" if cost is not None else "n/a"
        click.echo(
            f"\n--- Result: {subtype} | turns: {num_turns} | cost: {cost_str} ---",
            err=True,
        )
        structured_output = event.get("structured_output")
        if structured_output is not None:
            click.echo(json.dumps(structured_output, indent=2))

    elif event_type == "error":
        click.echo(f"Error: {event.get('error', 'unknown')}", err=True)
    return printed_text


def _run_cli_agent(request: QueryRequest, request_id: str, *, json_output: bool) -> RunOutcome:
    """Run once and report success only after the stream and cleanup finish."""
    from .sandbox import run_agent_in_sandbox

    outcome = RunOutcome(model=request.model)

    async def _run() -> None:
        result = None
        printed_text = False
        async for line in run_agent_in_sandbox(request, request_id):
            previous_error = outcome.error
            event = outcome.consume(line)
            if json_output:
                click.echo(line)
            if event.get("type") == "result" and not previous_error:
                result = event
            elif not json_output and not outcome.error:
                printed_text |= _print_event(event)

        if error := outcome.terminal_error:
            if result and isinstance(result.get("errors"), list):
                details = [item for item in result["errors"] if isinstance(item, str)]
                if details:
                    error += "\n" + "\n".join(details)
            raise click.ClickException(error)
        if result and not json_output:
            text = result.get("result")
            if text and not printed_text and result.get("structured_output") is None:
                click.echo(text)
            _print_event(result)

    try:
        asyncio.run(_run())
    except KeyboardInterrupt as exc:
        click.echo("Interrupted.", err=True)
        raise SystemExit(130) from exc
    except (ValueError, RuntimeError, SandboxException, AuthenticationException) as exc:
        raise click.ClickException(outcome.error or str(exc)) from exc
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(outcome.error or "Agent execution interrupted") from exc
    return outcome


def _print_starter_list() -> None:
    """Print the bundled starter catalog."""
    click.echo("Available starters:\n")
    for starter in list_starters():
        click.echo(f"  {starter.slug:18s} {starter.description}")
        if starter.aliases:
            click.echo(f"  {'aliases:':18s} {', '.join(starter.aliases)}")
        click.echo()


def _prompt_for_starter() -> StarterDefinition:
    """Interactively choose a starter from the catalog."""
    _print_starter_list()
    starter_name = click.prompt(
        "Starter",
        type=click.Choice([starter.slug for starter in list_starters()], case_sensitive=False),
        default="general-assistant",
        show_choices=False,
    )
    return resolve_starter(starter_name)


def _read_project_config_for_listing() -> tuple[dict | None, str | None]:
    """Read sandstorm.json for informational status output."""
    config_path = _get_config_path()
    if not config_path.exists():
        return None, None
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, f"expected a JSON object, got {type(raw).__name__}"
    return raw, None


def _load_project_config_for_editing() -> tuple[Path, dict]:
    """Load sandstorm.json as a mutable JSON object for CLI edits."""
    config_path = _get_config_path()
    if not config_path.exists():
        raise click.ClickException(
            "sandstorm.json not found in the current directory. "
            "Run `ds init` first or create a sandstorm.json file."
        )
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"Invalid sandstorm.json: {exc}") from exc
    except OSError as exc:
        raise click.ClickException(f"Failed to read {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise click.ClickException(
            f"sandstorm.json must contain a JSON object, got {type(raw).__name__}."
        )
    return config_path, raw


def _write_project_config(config_path: Path, config: dict) -> None:
    """Write sandstorm.json with stable formatting."""
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _toolpack_status(config: dict | None, toolpack: ToolpackDefinition) -> str:
    """Return installed status for a bundled toolpack."""
    if config is None:
        return "no project"
    mcp_servers = config.get("mcp_servers")
    if not isinstance(mcp_servers, dict):
        return "not installed"
    existing = mcp_servers.get(toolpack.mcp_server_name)
    if existing is None:
        return "not installed"
    canonical = clone_mcp_server_config(toolpack)
    if existing == canonical:
        return "installed"
    return "customized (use --force)"


def _print_toolpack_list() -> None:
    """Print the bundled toolpack catalog."""
    config, error = _read_project_config_for_listing()
    click.echo("Available toolpacks:\n")
    for toolpack in list_toolpacks():
        click.echo(f"  {toolpack.slug:18s} {toolpack.description}")
        click.echo(f"  {'env vars:':18s} {', '.join(toolpack.required_env_vars)}")
        click.echo(f"  {'status:':18s} {_toolpack_status(config, toolpack)}")
        click.echo()
    if error:
        click.echo(f"Note: current sandstorm.json status unavailable ({error}).", err=True)


def _is_empty_directory(path: Path) -> bool:
    return path.is_dir() and not any(path.iterdir())


def _suggest_destination(default_path: Path) -> Path:
    """Return the first available sibling destination."""
    for suffix in range(2, 100):
        candidate = default_path.with_name(f"{default_path.name}-{suffix}")
        if not candidate.exists():
            return candidate
    raise click.ClickException(f"Could not find an available directory name near {default_path}.")


def _prompt_for_destination(default_path: Path) -> Path:
    """Prompt until the user chooses a writable destination."""
    click.echo(
        f"Default destination {default_path} already exists and is not empty."
        " Choose a different directory."
    )
    suggestion = _suggest_destination(default_path)
    while True:
        raw_value = click.prompt("Destination directory", default=str(suggestion))
        destination = Path(raw_value).expanduser()
        if not destination.exists() or _is_empty_directory(destination):
            return destination
        click.echo(
            f"{destination} already exists and is not empty. Choose a different directory.",
            err=True,
        )


def _validate_existing_destination(destination: Path, force: bool) -> None:
    """Validate the destination root before any writes happen."""
    if destination.exists() and not destination.is_dir():
        raise click.ClickException(f"Destination {destination} exists and is not a directory.")
    if destination.exists() and not _is_empty_directory(destination) and not force:
        raise click.ClickException(
            f"Destination {destination} already exists and is not empty. "
            "Use --force to overwrite starter-managed files."
        )


def _resolve_scaffold_target(destination: Path, relative_path: str) -> Path:
    """Resolve a scaffold target and ensure it stays within the destination root."""
    destination_root = destination.resolve()
    target = (destination_root / relative_path).resolve()
    if not target.is_relative_to(destination_root):
        raise click.ClickException(
            f"Refusing to write {relative_path}: resolves outside {destination}."
        )
    return target


def _validate_scaffold_targets(destination: Path, files: dict[str, str], force: bool) -> None:
    """Validate target paths so scaffolding does not partially write files."""
    required_dirs = {destination.resolve()}
    for relative_path in files:
        required_dirs.add(_resolve_scaffold_target(destination, relative_path).parent)

    for directory in sorted(required_dirs):
        current = directory
        while True:
            if current.exists():
                if not current.is_dir():
                    raise click.ClickException(
                        f"Cannot create {directory}: {current} exists and is not a directory."
                    )
                break
            if current == current.parent:
                break
            current = current.parent

    for relative_path in sorted(files):
        target = _resolve_scaffold_target(destination, relative_path)
        if target.exists() and target.is_dir():
            raise click.ClickException(f"Cannot overwrite directory {target} with a file.")
        if target.exists() and not force:
            raise click.ClickException(
                f"Target {target} already exists. Use --force to overwrite starter-managed files."
            )


def _write_scaffold(destination: Path, files: dict[str, str]) -> None:
    """Write starter files into the destination directory."""
    destination.mkdir(parents=True, exist_ok=True)
    for relative_path, content in sorted(files.items()):
        target = _resolve_scaffold_target(destination, relative_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _get_env_value(name: str) -> str:
    """Return a trimmed environment value or an empty string."""
    return os.environ.get(name, "").strip()


def _read_env_values(path: Path) -> dict[str, str]:
    """Read a dotenv file into trimmed string values."""
    if not path.is_file():
        return {}
    return {
        key: value.strip() if isinstance(value, str) else ""
        for key, value in dotenv_values(path).items()
    }


def _read_project_env_values() -> dict[str, str]:
    """Read the current project's .env file for project-local secrets."""
    return _read_env_values(Path.cwd() / ".env")


def _copy_env_values(values: dict[str, str], *names: str) -> None:
    """Copy present environment values into the target mapping."""
    for name in names:
        value = _get_env_value(name)
        if value:
            values[name] = value


def _resolve_init_env_values() -> tuple[dict[str, str], list[str]]:
    """Resolve provider-specific env vars for `ds init`."""
    values: dict[str, str] = {}
    missing: list[str] = []

    e2b_api_key = _get_env_value("E2B_API_KEY")
    if e2b_api_key:
        values["E2B_API_KEY"] = e2b_api_key
    else:
        missing.append("E2B_API_KEY")

    from .models import resolve_provider

    try:
        _, settings, required = resolve_provider()
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    values.update(settings)
    _copy_env_values(values, *_MODEL_OVERRIDE_ENV_KEYS)
    return values, [*missing, *required]


def _missing_env_names(env_values: dict[str, str], required_names: list[str]) -> list[str]:
    """Return required env names that are still unset after prompting."""
    return [name for name in required_names if not env_values.get(name)]


def _sanitize_env_value(value: str) -> str:
    """Flatten embedded newlines so pasted secrets don't corrupt .env format."""
    return value.replace("\r", " ").replace("\n", " ")


def _upsert_env_file(
    path: Path,
    name: str,
    value: str,
    *,
    quote_mode: str,
    chmod_private_on_create: bool = False,
) -> bool:
    """Upsert a key in a dotenv-style file."""
    sanitized = _sanitize_env_value(value)
    current_values = _read_env_values(path)
    if name in current_values and current_values[name] == sanitized:
        return False

    created = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    set_key(str(path), name, sanitized, quote_mode=quote_mode)
    if chmod_private_on_create and created:
        path.chmod(0o600)
    return True


def _resolve_toolpack_env_vars(toolpack: ToolpackDefinition) -> dict[str, str]:
    """Resolve required env vars for a bundled toolpack."""
    values: dict[str, str] = {}
    project_env = _read_project_env_values()
    for name in toolpack.required_env_vars:
        value = project_env.get(name, "") or _get_env_value(name)
        if not value:
            value = click.prompt(name, type=str).strip()
        if not value:
            raise click.ClickException(f"{name} is required to install {toolpack.slug}.")
        values[name] = value
    return values


_CUSTOM_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CUSTOM_ENV_NAME_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")


def _build_custom_toolpack(
    *,
    slug: str,
    package: str,
    runtime: str,
    envs: tuple[str, ...],
    args: tuple[str, ...],
) -> ToolpackDefinition:
    """Build an ad-hoc ToolpackDefinition from `ds add --custom` flags."""
    if not _CUSTOM_SLUG_PATTERN.match(slug):
        raise click.BadParameter(
            f"--custom slug {slug!r} must match {_CUSTOM_SLUG_PATTERN.pattern} "
            "(lower-case, digits, underscore, dash).",
            param_hint="--custom",
        )
    for env_name in envs:
        if not _CUSTOM_ENV_NAME_PATTERN.match(env_name):
            raise click.BadParameter(
                f"--env {env_name!r} must match {_CUSTOM_ENV_NAME_PATTERN.pattern} "
                "(upper-case, digits, underscore, first char not a digit). "
                "This catches typos like 'MY KEY' or '123BADNAME' at CLI time.",
                param_hint="--env",
            )
    # npx always wants a -y to skip the prompt; uvx runs the package directly.
    runtime_cmd = runtime.lower()
    command_args = ["-y", package, *args] if runtime_cmd == "npx" else [package, *args]
    env_map = {name: f"${{{name}}}" for name in envs}
    return ToolpackDefinition(
        slug=slug,
        title=slug,
        description=f"Custom MCP server: {runtime_cmd} {package}",
        required_env_vars=tuple(envs),
        mcp_server_name=slug,
        mcp_server_config={
            "command": runtime_cmd,
            "args": command_args,
            "env": env_map,
        },
    )


def _install_toolpack_config(
    config: dict,
    toolpack: ToolpackDefinition,
    *,
    force: bool,
) -> bool:
    """Apply a bundled toolpack to sandstorm.json."""
    changed = False

    mcp_servers = config.get("mcp_servers")
    if mcp_servers is None:
        mcp_servers = {}
        config["mcp_servers"] = mcp_servers
        changed = True
    elif not isinstance(mcp_servers, dict):
        raise click.ClickException("sandstorm.json field 'mcp_servers' must be an object.")

    server_name = toolpack.mcp_server_name
    canonical = clone_mcp_server_config(toolpack)
    existing = mcp_servers.get(server_name)
    if existing is None:
        mcp_servers[server_name] = canonical
        changed = True
    elif existing != canonical:
        if not force:
            raise click.ClickException(
                f"sandstorm.json already defines mcp_servers.{server_name}. "
                "Use --force to overwrite it."
            )
        mcp_servers[server_name] = canonical
        changed = True

    allowed_tools = config.get("allowed_tools")
    if allowed_tools is not None:
        if not isinstance(allowed_tools, list) or not all(
            isinstance(tool, str) for tool in allowed_tools
        ):
            raise click.ClickException(
                "sandstorm.json field 'allowed_tools' must be a list of strings."
            )
        for tool in toolpack.allowed_tools:
            if tool not in allowed_tools:
                allowed_tools.append(tool)
                changed = True

    return changed


def _uses_default_openrouter_base_url(env_values: dict[str, str], missing: list[str]) -> bool:
    """Return True when init will write the default OpenRouter Anthropic-compatible URL."""
    return (
        not _get_env_value("ANTHROPIC_BASE_URL")
        and env_values.get("ANTHROPIC_BASE_URL") == "https://openrouter.ai/api"
        and ("OPENROUTER_API_KEY" in env_values or "OPENROUTER_API_KEY" in missing)
    )


def _maybe_prompt_for_env_file(destination: Path) -> tuple[bool, list[str]]:
    """Prompt for missing provider settings and optionally write .env."""
    env_path = destination / ".env"
    if env_path.exists():
        click.echo("Skipped .env setup because the destination already has a .env file.")
        return False, []

    env_values, missing = _resolve_init_env_values()
    if not missing:
        return False, []

    if _uses_default_openrouter_base_url(env_values, missing):
        click.echo("Using default OpenRouter base URL: https://openrouter.ai/api")

    click.echo("\nAdd the missing provider settings so this starter is runnable right away.\n")
    prompt_names = [name for name in missing if name != "E2B_API_KEY"]
    if "E2B_API_KEY" in missing:
        prompt_names.append("E2B_API_KEY")
    for name in prompt_names:
        env_values[name] = click.prompt(name, type=str).strip()

    remaining_missing = _missing_env_names(env_values, missing)
    if remaining_missing:
        click.echo(
            "Skipped .env setup because some required provider settings were left blank.",
            err=True,
        )
        return False, remaining_missing

    env_values = {
        name: _sanitize_env_value(value)
        for name, value in env_values.items()
        if _sanitize_env_value(value)
    }
    if not env_values:
        return False, missing
    for name, value in env_values.items():
        _upsert_env_file(env_path, name, value, quote_mode="always", chmod_private_on_create=True)
    return True, []


def _print_init_next_steps(
    destination: Path, starter: StarterDefinition, env_written: bool, missing: list[str]
) -> None:
    """Print concise next steps after scaffolding."""
    click.echo(f"\nInitialized {starter.slug} in {destination}.")
    if env_written:
        click.echo("Wrote .env with your provider settings.")
    elif missing:
        click.echo("Fill in .env.example or create a .env with: " + ", ".join(missing) + ".")

    click.echo("\nNext steps:")
    click.echo(f"  cd {destination}")
    click.echo(f"  {starter.next_step_command}")


@click.group(cls=_DefaultQueryGroup)
@click.version_option(version=__version__, prog_name="sandstorm")
def cli() -> None:
    """Sandstorm — Run Claude agents in E2B sandboxes."""


@cli.command()
@click.option("--host", default="0.0.0.0", help="Bind address.")
@click.option("--port", "-p", default=8000, type=int, help="Bind port.")
@click.option("--reload", is_flag=True, help="Enable auto-reload for development.")
def serve(host: str, port: int, reload: bool) -> None:
    """Start the Sandstorm API server."""
    load_dotenv()

    import uvicorn

    uvicorn.run("sandstorm.main:app", host=host, port=port, reload=reload)


@cli.command()
@click.argument("starter_name", required=False)
@click.argument("directory", required=False, type=click.Path(path_type=Path))
@click.option("--list", "show_list", is_flag=True, help="List available starters.")
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite starter-managed files when the destination already exists.",
)
def init(starter_name: str | None, directory: Path | None, show_list: bool, force: bool) -> None:
    """Scaffold a starter project with sandstorm.json and companion files."""
    load_dotenv()

    if show_list:
        if starter_name or directory is not None:
            raise click.UsageError("--list cannot be combined with starter arguments.")
        _print_starter_list()
        return

    interactive = starter_name is None
    if interactive:
        starter = _prompt_for_starter()
    else:
        try:
            starter = resolve_starter(starter_name or "")
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="starter") from exc
    default_destination = Path(starter.slug)

    if directory is not None:
        destination = directory.expanduser()
    elif interactive:
        destination = (
            default_destination
            if (
                force
                or not default_destination.exists()
                or _is_empty_directory(default_destination)
            )
            else _prompt_for_destination(default_destination)
        )
    else:
        destination = default_destination

    focus_sentence = None
    if interactive:
        focus_sentence = click.prompt(
            "What should this agent help with?",
            default="",
            show_default=False,
        ).strip()

    scaffold = scaffold_files(starter, focus_sentence)
    _validate_existing_destination(destination, force)
    _validate_scaffold_targets(destination, scaffold, force)
    _write_scaffold(destination, scaffold)
    if interactive:
        env_written, missing = _maybe_prompt_for_env_file(destination)
    elif (destination / ".env").exists():
        env_written, missing = False, []
    else:
        env_written = False
        _, missing = _resolve_init_env_values()
    _print_init_next_steps(destination, starter, env_written, missing)


@cli.command()
@click.argument("toolpack_name", required=False)
@click.option("--list", "show_list", is_flag=True, help="List available toolpacks.")
@click.option(
    "--force",
    is_flag=True,
    help="Overwrite the toolpack's existing MCP server config when it differs.",
)
@click.option(
    "--custom",
    "custom_slug",
    default=None,
    help=(
        "Wire an arbitrary MCP server under this slug (e.g. --custom zapier). "
        "Use with --package plus --env / --arg / --runtime."
    ),
)
@click.option(
    "--package",
    "custom_package",
    default=None,
    help="Package name for --custom (npm package for npx, or PyPI name for uvx).",
)
@click.option(
    "--runtime",
    "custom_runtime",
    type=click.Choice(["npx", "uvx"], case_sensitive=False),
    default="npx",
    show_default=True,
    help="Runtime command for --custom (npx or uvx).",
)
@click.option(
    "--env",
    "custom_envs",
    multiple=True,
    help="Env var the custom server needs (repeatable). Added to .env.example.",
)
@click.option(
    "--arg",
    "custom_args",
    multiple=True,
    help="Extra positional arg passed after the package (repeatable).",
)
def add(
    toolpack_name: str | None,
    show_list: bool,
    force: bool,
    custom_slug: str | None,
    custom_package: str | None,
    custom_runtime: str,
    custom_envs: tuple[str, ...],
    custom_args: tuple[str, ...],
) -> None:
    """Install a bundled toolpack, or wire an arbitrary MCP with --custom."""
    load_dotenv()

    if show_list:
        if toolpack_name or custom_slug:
            raise click.UsageError("--list cannot be combined with a toolpack name.")
        _print_toolpack_list()
        return

    if custom_slug:
        if toolpack_name:
            raise click.UsageError("Provide either a bundled toolpack name OR --custom, not both.")
        if not custom_package:
            raise click.UsageError("--custom requires --package.")
        toolpack = _build_custom_toolpack(
            slug=custom_slug,
            package=custom_package,
            runtime=custom_runtime,
            envs=custom_envs,
            args=custom_args,
        )
    elif toolpack_name:
        try:
            toolpack = resolve_toolpack(toolpack_name)
        except ValueError as exc:
            raise click.BadParameter(str(exc), param_hint="toolpack") from exc
    else:
        raise click.UsageError("Provide a toolpack name, --custom, or --list.")

    config_path, config = _load_project_config_for_editing()
    has_allowed_tools = "allowed_tools" in config
    config_changed = _install_toolpack_config(config, toolpack, force=force)
    env_values = _resolve_toolpack_env_vars(toolpack)
    if config_changed:
        _write_project_config(config_path, config)

    env_path = Path.cwd() / ".env"
    example_path = Path.cwd() / ".env.example"
    env_files_changed = False
    for name, value in env_values.items():
        env_files_changed |= _upsert_env_file(
            env_path,
            name,
            value,
            quote_mode="always",
            chmod_private_on_create=True,
        )
        env_files_changed |= _upsert_env_file(example_path, name, "", quote_mode="never")

    if config_changed:
        click.echo(f"Installed {toolpack.slug} in {config_path.name}.")
    else:
        click.echo(f"{toolpack.slug} is already installed.")
    if toolpack.allowed_tools and not has_allowed_tools:
        click.echo(
            "Note: sandstorm.json has no allowed_tools list, so no MCP tool patterns were "
            "added. All tools remain allowed until you define allowed_tools explicitly."
        )
    if env_files_changed:
        click.echo("Updated .env and .env.example.")
    else:
        click.echo(".env and .env.example already match.")


@cli.command()
@click.argument("prompt")
@click.option("--model", "-m", default=None, help="Model to use.")
@click.option("--max-turns", default=None, type=int, help="Maximum agent turns.")
@click.option(
    "--timeout",
    "-t",
    type=click.IntRange(5, 3600),
    help="Sandbox timeout in seconds. Defaults to sandstorm.json or 300.",
)
@click.option("--json-output", is_flag=True, help="Output raw JSON lines.")
@click.option(
    "--anthropic-api-key",
    default=None,
    help="Anthropic API key [env: ANTHROPIC_API_KEY].",
)
@click.option(
    "--e2b-api-key",
    default=None,
    help="E2B API key [env: E2B_API_KEY].",
)
@click.option(
    "--openrouter-api-key",
    default=None,
    help="OpenRouter API key [env: OPENROUTER_API_KEY].",
)
@click.option(
    "--file",
    "-f",
    "file_paths",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, resolve_path=True),
    help="File to upload to the sandbox (repeatable).",
)
def query(
    prompt: str,
    model: str | None,
    max_turns: int | None,
    timeout: int | None,
    json_output: bool,
    anthropic_api_key: str | None,
    e2b_api_key: str | None,
    openrouter_api_key: str | None,
    file_paths: tuple[str, ...],
) -> None:
    """Run a one-off agent query in a sandbox."""
    load_dotenv()

    logging.basicConfig(
        level=logging.INFO,
        format=_LOG_FORMAT,
        datefmt=_LOG_DATEFMT,
        stream=sys.stderr,
    )

    files: dict[str, str] | None = None
    if file_paths:
        files = {}
        cwd = Path.cwd()
        # Match QueryRequest.validate_file_paths: 10 MB per file and 20 files
        # total. Guarding here avoids a p.read_text() OOM on huge files before
        # Pydantic's validator would reject the request.
        _CLI_MAX_FILE_BYTES = 10 * 1024 * 1024
        _CLI_MAX_FILE_COUNT = 20
        if len(file_paths) > _CLI_MAX_FILE_COUNT:
            click.echo(
                f"Error: too many files ({len(file_paths)}, max {_CLI_MAX_FILE_COUNT})",
                err=True,
            )
            raise SystemExit(1)
        for fp in file_paths:
            p = Path(fp)
            try:
                size = p.stat().st_size
            except OSError as exc:
                click.echo(f"Error: cannot stat {p}: {exc}", err=True)
                raise SystemExit(1) from exc
            if size > _CLI_MAX_FILE_BYTES:
                click.echo(
                    f"Error: {p.name} is {size:,} bytes (max {_CLI_MAX_FILE_BYTES:,})",
                    err=True,
                )
                raise SystemExit(1)
            try:
                rel_path = p.relative_to(cwd)
            except ValueError:
                rel_path = Path(p.name)
            key = str(rel_path)
            try:
                files[key] = p.read_text()
            except UnicodeDecodeError as exc:
                click.echo(f"Error: {key} is not a text file", err=True)
                raise SystemExit(1) from exc

    request = _cli_request(
        prompt=prompt,
        model=model,
        max_turns=max_turns,
        timeout=timeout,
        files=files,
        anthropic_api_key=anthropic_api_key,
        e2b_api_key=e2b_api_key,
        openrouter_api_key=openrouter_api_key,
    )
    _run_cli_agent(request, "cli", json_output=json_output)


cli.add_command(query, name="run")


@cli.command()
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
def upgrade(yes: bool) -> None:
    """Check PyPI for a newer duvo-sandstorm and upgrade in place.

    Prints the CHANGELOG diff between the current and latest version so you
    can see what's coming before confirming. Prompts separately before
    rebuilding the E2B template (which costs credits).
    """
    import importlib.metadata
    import subprocess

    try:
        current = importlib.metadata.version("duvo-sandstorm")
    except importlib.metadata.PackageNotFoundError:
        click.echo("Error: duvo-sandstorm is not installed from a distribution.", err=True)
        raise SystemExit(1) from None

    try:
        req = urllib.request.Request(
            "https://pypi.org/pypi/duvo-sandstorm/json",
            headers={"Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, json.JSONDecodeError) as exc:
        click.echo(f"Error: could not query PyPI ({exc}).", err=True)
        raise SystemExit(1) from exc

    latest = data.get("info", {}).get("version", "")
    if not latest:
        click.echo("Error: PyPI response missing version info.", err=True)
        raise SystemExit(1)

    click.echo(f"Installed: {current}")
    click.echo(f"Latest:    {latest}")

    if current == latest:
        click.echo("Already up to date.")
        return

    # Fetch the release notes ("description" field is the long description /
    # README, not changelog — use "releases" metadata instead if available)
    release_info = data.get("releases", {}).get(latest, [])
    if release_info:
        upload_time = release_info[0].get("upload_time_iso_8601", "?")
        click.echo(f"Released:  {upload_time}")

    click.echo()
    if not yes and not click.confirm(f"Upgrade to {latest}?", default=True):
        click.echo("Cancelled.")
        return

    # Use uv pip when invoked in a uv project; fall back to pip
    has_uv = subprocess.run(["which", "uv"], capture_output=True, check=False).returncode == 0
    cmd = (
        ["uv", "pip", "install", "-U", "duvo-sandstorm"]
        if has_uv
        else [sys.executable, "-m", "pip", "install", "-U", "duvo-sandstorm"]
    )
    click.echo(f"\nRunning: {' '.join(cmd)}")
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        click.echo(f"Error: upgrade failed (exit {result.returncode}).", err=True)
        raise SystemExit(result.returncode)

    click.echo(f"\nUpgraded duvo-sandstorm {current} -> {latest}")
    click.echo(
        "\nIf the Agent SDK pin changed in this release, rebuild the E2B template"
        " (~60s and E2B credits):\n  uv run python build_template.py"
    )


@cli.command()
@click.option(
    "--deep",
    is_flag=True,
    help="Also spin up a throwaway E2B sandbox and run a command (costs E2B credits).",
)
def doctor(deep: bool) -> None:
    """Run first-run preflight checks. Prints a colored pass/fail table with fix hints."""
    load_dotenv()
    from .doctor import print_check_table, run_checks

    try:
        results = asyncio.run(run_checks(deep=deep))
    except KeyboardInterrupt as exc:
        raise SystemExit(130) from exc

    if not print_check_table(results, header="Sandstorm preflight"):
        raise SystemExit(1)


def _replay_tools(requested: str | None, snapshot: dict, *, slack: bool) -> list[str]:
    """Replays never automatically repeat tool calls or inherit a Slack approval."""
    from .config import load_sandstorm_config

    tools = [name.strip() for name in (requested or "").split(",") if name.strip()]
    if not tools:
        return []
    if slack:
        raise click.ClickException("Slack replays are prompt-only. Omit --allowed-tools.")
    project = load_sandstorm_config() or {}
    for source in (snapshot, project):
        allowed = source.get("allowed_tools")
        if allowed is not None and (
            not isinstance(allowed, list) or any(tool not in allowed for tool in tools)
        ):
            raise click.ClickException(
                "Each requested tool must match the saved and current project rules when set."
            )
    return tools


@cli.command()
@click.argument("run_id")
@click.option("--model", "-m", default=None, help="Override the model used for the replay.")
@click.option("--budget", type=float, help="Positive SDK budget in USD, excluding sandbox costs.")
@click.option(
    "--allowed-tools",
    default=None,
    help="Opt into exact tools (e.g. Read,Glob). Replays default to no tools.",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False, resolve_path=True),
    default=None,
    help="Write the successful replay's Markdown report to this file. Defaults to stderr.",
)
@click.option("--json-output", is_flag=True, help="Stream raw JSON events to stdout.")
@click.option("--anthropic-api-key", default=None, help="Anthropic API key.")
@click.option("--e2b-api-key", default=None, help="E2B API key.")
@click.option("--openrouter-api-key", default=None, help="OpenRouter API key.")
def replay(
    run_id: str,
    model: str | None,
    budget: float | None,
    allowed_tools: str | None,
    output: str | None,
    json_output: bool,
    anthropic_api_key: str | None,
    e2b_api_key: str | None,
    openrouter_api_key: str | None,
) -> None:
    """Run a stored prompt in a fresh sandbox using current credentials.

    The original transcript stays in the original sandbox. Explicitly enabling
    tools can repeat actions. Slack replays use only the requester's prompt
    and cannot use tools or attachments.
    """
    load_dotenv()
    logging.basicConfig(
        level=logging.INFO,
        format=_LOG_FORMAT,
        datefmt=_LOG_DATEFMT,
        stream=sys.stderr,
    )

    from .store import run_store

    original = run_store.get(run_id)
    if original is None:
        raise click.ClickException(f"run_id {run_id!r} not found in run store")
    if original.status == "running":
        raise click.ClickException("Wait until the original run has finished.")
    # The display prompt is truncated at 100 characters and may omit constraints.
    if not original.raw_prompt.strip():
        raise click.ClickException("This run has no saved full prompt to replay.")
    if budget is not None and (not math.isfinite(budget) or budget <= 0):
        raise click.BadParameter("Use a positive, finite USD amount.", param_hint="--budget")

    snapshot = original.config_snapshot or {}
    slack = original.thread_ts is not None
    if slack and ("files" in snapshot or original.raw_prompt.startswith("Thread context:\n")):
        raise click.ClickException(
            "This legacy Slack record may include thread history. Run a new prompt instead."
        )
    tools = _replay_tools(allowed_tools, snapshot, slack=slack)
    mcp_servers = [tool.split("__", 2)[1] for tool in tools if tool.startswith("mcp__")]

    request = _cli_request(
        prompt=original.raw_prompt,
        model=model or snapshot.get("model") or original.model,
        max_turns=snapshot.get("max_turns"),
        timeout=snapshot.get("timeout"),
        files=None if slack else snapshot.get("files"),
        output_format={} if slack else None,
        allowed_tools=tools,
        allowed_mcp_servers=mcp_servers,
        allowed_skills=None if "Skill" in tools else [],
        allowed_agents=None if {"Agent", "Task"}.intersection(tools) else [],
        anthropic_api_key=anthropic_api_key,
        e2b_api_key=e2b_api_key,
        openrouter_api_key=openrouter_api_key,
        max_budget_usd=budget,
    )
    request._memory_scopes = frozenset()

    replay_id = f"replay-{secrets.token_hex(3)}"
    click.echo(
        f"Replaying {run_id} as {replay_id} in a fresh sandbox "
        f"(model={request.model or 'default'}, tools={','.join(tools) or 'none'}).",
        err=True,
    )
    if slack:
        click.echo(
            "Slack prompt only. Thread history, attachments, memory and approvals are excluded.",
            err=True,
        )
    elif original.files_count > len(request.files or {}):
        click.echo("Warning: some original attachments were not saved.", err=True)

    outcome = _run_cli_agent(request, replay_id, json_output=json_output)
    report_lines = _format_replay_report(
        original=original,
        replay_id=replay_id,
        replay_cost=outcome.cost_usd,
        replay_turns=outcome.num_turns,
        replay_duration=time.monotonic() - outcome.started,
        replay_model=outcome.model,
        budget=budget,
    )
    report = "\n".join(report_lines)
    if output:
        try:
            Path(output).write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            raise click.ClickException(
                f"Replay completed, but the report could not be saved to {output}: {exc}"
            ) from exc
        click.echo(f"\nReport written to {output}", err=True)
    else:
        click.echo("\n" + report, err=True)


@cli.command()
@click.argument("run_id")
@click.option(
    "--server",
    default="http://localhost:8000",
    show_default=True,
    help="Sandstorm server URL.",
)
@click.option(
    "--api-key",
    default=None,
    help="Sandstorm API token [env: SANDSTORM_API_KEY].",
)
def cancel(run_id: str, server: str, api_key: str | None) -> None:
    """Cancel an in-flight run by id.

    Posts to `<server>/runs/<run_id>/cancel`. Returns non-zero when the run
    id is unknown (404) or already finished (409).
    """
    load_dotenv()
    token = api_key or os.environ.get("SANDSTORM_API_KEY", "")
    url = server.rstrip("/") + f"/runs/{run_id}/cancel"
    req = urllib.request.Request(url, method="POST", data=b"")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            click.echo(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace") if exc.fp else ""
        click.echo(f"Error: HTTP {exc.code}: {detail}", err=True)
        raise SystemExit(1) from exc
    except urllib.error.URLError as exc:
        click.echo(f"Error: {exc.reason}", err=True)
        raise SystemExit(1) from exc


def _format_replay_report(
    *,
    original,
    replay_id: str,
    replay_cost: float | None,
    replay_turns: int | None,
    replay_duration: float,
    replay_model: str | None,
    budget: float | None,
) -> list[str]:
    """Build a Markdown table without treating missing metrics as zero."""

    def _delta(new: float | None, old: float | None) -> str:
        if old is None or new is None:
            return "n/a"
        diff = new - old
        pct = f" ({diff / old:+.1%})" if old else ""
        arrow = "↓" if diff < 0 else ("↑" if diff > 0 else "→")
        return f"{arrow} {diff:+.4f}{pct}"

    cost = f"{replay_cost:.4f}" if replay_cost is not None else "n/a"
    lines = [
        f"# Replay report: {original.id} → {replay_id}",
        "",
        "| Metric | Original | Replay | Δ |",
        "| --- | --- | --- | --- |",
        f"| Model | {original.model or 'default'} | {replay_model or 'default'} | n/a |",
        f"| Cost (USD) | {original.cost_usd if original.cost_usd is not None else 'n/a'} | "
        f"{cost} | {_delta(replay_cost, original.cost_usd)} |",
        f"| Turns | {original.num_turns if original.num_turns is not None else 'n/a'} | "
        f"{replay_turns if replay_turns is not None else 'n/a'} | "
        f"{_delta(replay_turns, original.num_turns)} |",
        f"| Duration (s) | "
        f"{original.duration_secs if original.duration_secs is not None else 'n/a'} | "
        f"{replay_duration:.1f} | {_delta(replay_duration, original.duration_secs)} |",
    ]
    if budget is not None:
        lines.append(f"| SDK budget | n/a | USD {budget:g} | n/a |")
    lines.append("")
    lines.append("> Replayed the saved prompt in a fresh sandbox.")
    return lines


# ── Webhook management ─────────────────────────────────────────────────────


def _get_e2b_api_key(explicit: str | None) -> str:
    """Resolve E2B API key from flag, env, or .env file."""
    key = explicit or os.environ.get("E2B_API_KEY", "")
    if not key:
        click.echo("Error: E2B API key required (--e2b-api-key or E2B_API_KEY)", err=True)
        raise SystemExit(1)
    return key


def _cli_webhook_request(
    method: str, path: str, api_key: str, data: dict | None = None
) -> dict | list | None:
    """CLI wrapper around webhook_request that exits on error."""
    try:
        return webhook_request(method, path, api_key, data)
    except E2BApiError as exc:
        click.echo(f"Error: {exc}", err=True)
        raise SystemExit(1) from exc


def _require_http_url(url: str) -> None:
    """Reject non-HTTP webhook URLs before making requests with urllib."""
    if not url.startswith(("http://", "https://")):
        click.echo("Error: URL must use http:// or https://", err=True)
        raise SystemExit(1)


@cli.group()
def trigger() -> None:
    """List and test Sandstorm triggers defined in sandstorm.json."""


@trigger.command("list")
def trigger_list() -> None:
    """List active triggers with their next fire time."""
    load_dotenv()
    from .config import load_sandstorm_config
    from .triggers import load_triggers

    config = load_sandstorm_config()
    if config is None:
        click.echo("No sandstorm.json in the current directory.")
        raise SystemExit(1)

    try:
        triggers = load_triggers(config)
    except ValueError as exc:
        click.echo(f"Invalid triggers: {exc}", err=True)
        raise SystemExit(1) from exc

    if not triggers:
        click.echo("No triggers defined.")
        return

    from datetime import UTC as _UTC
    from datetime import datetime as _dt

    from croniter import croniter

    click.echo(f"{'Name':<24} {'Type':<8} {'Details':<40} Next fire")
    click.echo("-" * 90)
    for t in triggers:
        if t.type == "cron":
            now = _dt.now(_UTC)
            nxt = croniter(t.schedule or "", now).get_next(_dt)
            next_str = nxt.strftime("%Y-%m-%d %H:%M:%S UTC")
            click.echo(f"{t.name:<24} {t.type:<8} {t.schedule or '':<40} {next_str}")
        elif t.type == "webhook":
            secret_str = "secret-required" if t.secret else "OPEN (no secret)"
            details = f"{t.path or ''} ({secret_str})"
            click.echo(f"{t.name:<24} {t.type:<8} {details:<40} on-demand")
        else:  # reaction
            ch = ",".join(t.channels) or "<any channel>"
            details = f":{t.emoji or ''}: in {ch}"
            click.echo(f"{t.name:<24} {t.type:<8} {details:<40} on-reaction")


def _trigger_preview(trigger, fixture: Path | None) -> str:
    """Render the same trigger prompt as an incoming event, without contacting any service."""
    from .triggers import render_prompt

    if trigger.type == "cron":
        if fixture is not None:
            raise click.UsageError("Cron triggers have no event data. Omit --fixture.")
        return trigger.prompt

    data = {}
    if fixture is not None:
        try:
            with fixture.open("rb") as stream:
                raw = stream.read(1_000_001)
            if len(raw) > 1_000_000:
                raise click.BadParameter("Limit fixtures to 1 MB.", param_hint="--fixture")
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            raise click.BadParameter(
                "Provide a readable UTF-8 JSON file.", param_hint="--fixture"
            ) from exc

    def invalid(message: str) -> click.BadParameter:
        return click.BadParameter(message, param_hint="--fixture")

    if not isinstance(data, dict):
        raise invalid("Expected a JSON object.")
    if trigger.type == "webhook":
        body, headers = data.get("body", {}), data.get("headers", {})
        if data.keys() - {"body", "headers"}:
            raise invalid("Webhook fixtures accept only body and headers.")
        if not isinstance(body, dict) or not isinstance(headers, dict):
            raise invalid("Both body and headers must be objects.")
        if any(not isinstance(value, str) for value in headers.values()):
            raise invalid("Header values must be strings.")
        return render_prompt(trigger.prompt, body=body, headers=headers)

    if data.keys() - {"message", "channel", "reaction"}:
        raise invalid("Reaction fixtures accept only message, channel and reaction.")
    message, channel = data.get("message", {}), data.get("channel", {})
    if (
        not isinstance(message, dict)
        or message.keys() - {"text", "user"}
        or any(not isinstance(value, str) for value in message.values())
    ):
        raise invalid("Use a message object with text and user strings.")
    fallback = trigger.channels[0] if len(trigger.channels) == 1 else ""
    if not isinstance(channel, dict) or channel.keys() - {"id"}:
        raise invalid("Use a channel object with an id string.")
    channel_id = channel.get("id", fallback)
    if not isinstance(channel_id, str) or ("id" in channel and not channel_id.strip()):
        raise invalid("channel.id must be a non-empty string.")
    if trigger.channels and channel_id and channel_id not in trigger.channels:
        raise invalid("The trigger excludes this channel.")
    if data.get("reaction", trigger.emoji) != trigger.emoji:
        raise invalid("The reaction must match the configured emoji.")
    return render_prompt(
        trigger.prompt, message=message, channel={"id": channel_id}, reaction=trigger.emoji
    )


@trigger.command("test")
@click.argument("name")
@click.option("--dry-run", is_flag=True, help="Preview the trigger prompt offline, without keys.")
@click.option(
    "--fixture",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON event data for a webhook or reaction preview. Requires --dry-run.",
)
def trigger_test(name: str, dry_run: bool, fixture: Path | None) -> None:
    """Run NAME directly with live tools, or use --dry-run to preview the template."""
    from .config import load_sandstorm_config
    from .triggers import load_triggers

    if fixture is not None and not dry_run:
        raise click.UsageError("--fixture requires --dry-run.")
    try:
        config = load_sandstorm_config()
        if config is None:
            raise click.ClickException("No sandstorm.json in the current directory.")
        triggers = load_triggers(config)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    match = next((t for t in triggers if t.name == name), None)
    if match is None:
        choices = ", ".join(t.name for t in triggers) or "(none)"
        raise click.ClickException(f"Unknown trigger {name!r}. Defined triggers: {choices}")
    if dry_run:
        prompt = _trigger_preview(match, fixture)
        if not prompt.strip():
            raise click.ClickException("The rendered prompt is empty. Check --fixture values.")
        click.echo(f"Dry run of {match.name} ({match.type}). No agent started.", err=True)
        click.echo(prompt)
        return

    load_dotenv()
    click.echo(
        "Live run. The agent can use configured tools and incur charges. "
        "Running the original prompt without event data or Slack approvals.",
        err=True,
    )
    request = _cli_request(
        prompt=match.prompt,
        team_id="__trigger__",
        user_id=match.name,
    )
    _run_cli_agent(request, f"trigger-{match.name}", json_output=False)


@cli.group()
def webhook() -> None:
    """Manage E2B lifecycle webhooks."""


@webhook.command("register")
@click.argument("url")
@click.option(
    "--secret",
    default=None,
    help="Webhook signature secret [env: SANDSTORM_WEBHOOK_SECRET].",
)
@click.option("--e2b-api-key", default=None, help="E2B API key [env: E2B_API_KEY].")
@click.option("--no-save", is_flag=True, help="Don't write secret to .env file.")
def webhook_register(url: str, secret: str | None, e2b_api_key: str | None, no_save: bool) -> None:
    """Register an E2B lifecycle webhook.

    URL is the public endpoint (e.g. https://your-server.com/webhooks/e2b).
    """
    load_dotenv()
    api_key = _get_e2b_api_key(e2b_api_key)
    _require_http_url(url)

    if not url.rstrip("/").endswith("/webhooks/e2b"):
        url = url.rstrip("/") + "/webhooks/e2b"
        click.echo(f"Using webhook URL: {url}", err=True)

    secret = secret or os.environ.get("SANDSTORM_WEBHOOK_SECRET", "")
    if not secret:
        secret = secrets.token_hex(32)
        click.echo(f"Generated webhook secret: {secret}", err=True)
        click.echo("Save this secret securely — it won't be shown again", err=True)

    payload: dict = {
        "name": "sandstorm",
        "url": url,
        "enabled": True,
        "signatureSecret": secret,
        "events": [
            "sandbox.lifecycle.created",
            "sandbox.lifecycle.updated",
            "sandbox.lifecycle.killed",
        ],
    }

    result = _cli_webhook_request("POST", "", api_key, payload)
    click.echo(f"Webhook registered: {json.dumps(result, indent=2)}")

    if not no_save:
        env_path = str(Path.cwd() / ".env")
        set_key(env_path, "SANDSTORM_WEBHOOK_SECRET", secret)
        click.echo("Saved SANDSTORM_WEBHOOK_SECRET to .env", err=True)


@webhook.command("list")
@click.option("--e2b-api-key", default=None, help="E2B API key [env: E2B_API_KEY].")
def webhook_list(e2b_api_key: str | None) -> None:
    """List registered E2B webhooks."""
    load_dotenv()
    api_key = _get_e2b_api_key(e2b_api_key)
    result = _cli_webhook_request("GET", "", api_key)

    if not result:
        click.echo("No webhooks registered.")
        return

    for wh in result if isinstance(result, list) else [result]:
        click.echo(
            f"  {wh.get('id', '?')}  {wh.get('name', '?'):20s}  "
            f"{wh.get('url', '?')}  enabled={wh.get('enabled', '?')}"
        )


@webhook.command("delete")
@click.argument("webhook_id")
@click.option("--e2b-api-key", default=None, help="E2B API key [env: E2B_API_KEY].")
def webhook_delete(webhook_id: str, e2b_api_key: str | None) -> None:
    """Delete an E2B webhook by ID."""
    load_dotenv()
    api_key = _get_e2b_api_key(e2b_api_key)
    _cli_webhook_request("DELETE", f"/{webhook_id}", api_key)
    click.echo(f"Webhook {webhook_id} deleted.")


@webhook.command("test")
@click.argument("url")
@click.option(
    "--secret",
    default=None,
    help="Webhook signature secret [env: SANDSTORM_WEBHOOK_SECRET].",
)
def webhook_test(url: str, secret: str | None) -> None:
    """Send a test event to a webhook endpoint to verify it's reachable."""
    load_dotenv()
    _require_http_url(url)
    secret = secret or os.environ.get("SANDSTORM_WEBHOOK_SECRET", "")

    payload = json.dumps(
        {
            "type": "sandbox.lifecycle.test",
            "sandboxId": "test-sandbox-000",
            "eventData": {"sandbox_metadata": {"request_id": "test0000"}},
        }
    ).encode()

    headers = {"Content-Type": "application/json"}
    if secret:
        import hashlib
        import hmac

        sig = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
        headers["e2b-signature"] = f"sha256={sig}"

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode(errors="replace")
            click.echo(f"✓ {resp.status}: {body}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        click.echo(f"✗ {exc.code}: {detail}", err=True)
        raise SystemExit(1) from exc
    except urllib.error.URLError as exc:
        click.echo(f"✗ Unreachable: {exc.reason}", err=True)
        raise SystemExit(1) from exc


# ── Slack bot ─────────────────────────────────────────────────────────────────


@cli.group()
def slack() -> None:
    """Sandstorm Slack bot."""


def _slack_manifest(http_url: str | None, search: bool, brain: bool) -> str:
    from .slack_manifest import render_manifest

    try:
        return render_manifest(http_url=http_url, search=search, brain=brain)
    except ImportError as exc:
        raise click.ClickException("Install the Slack extra with uv sync --extra slack") from exc
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--http-url") from exc


@slack.command("manifest")
@click.option("--http-url", help="Full HTTPS endpoint, e.g. https://example.org/slack/events.")
@click.option("--search/--no-search", default=True, help="Offer optional public Slack search.")
@click.option("--brain/--no-brain", default=True, help="Learn from joined public channels.")
def slack_manifest(http_url: str | None, search: bool, brain: bool) -> None:
    """Print the Slack manifest for review or installation. Defaults to Socket Mode."""
    click.echo(_slack_manifest(http_url, search, brain), nl=False)


@slack.command("setup")
@click.option("--search/--no-search", default=True, help="Offer optional public Slack search.")
@click.option("--brain/--no-brain", default=True, help="Learn from joined public channels.")
def slack_setup(search: bool, brain: bool) -> None:
    """Open Slack's app creation wizard for Socket Mode and save tokens to .env."""
    import urllib.parse
    import webbrowser

    load_dotenv()
    manifest_content = _slack_manifest(None, search, brain)

    click.echo("\n  Sandstorm Slack Bot Setup")
    click.echo("  " + "-" * 25 + "\n")
    if brain:
        click.echo(
            "  Sandstorm learns topics and source links in public channels it joins.\n"
            "  Review docs/slack.md and let members know before inviting it.\n"
            "  To skip channel learning, use ds slack setup --no-brain.\n"
        )

    # Step 1: Open browser with manifest
    encoded = urllib.parse.quote(manifest_content)
    create_url = f"https://api.slack.com/apps?new_app=1&manifest_yaml={encoded}"

    click.echo("  Step 1: Create your Slack app (opens browser)")
    click.echo('  Select your workspace and click "Create".')
    click.echo('  Then click "Install to Workspace" and approve.\n')

    try:
        opened = webbrowser.open(create_url)
    except webbrowser.Error:
        opened = False
    if not opened:
        click.echo(f"  Open this URL to create your app:\n{create_url}\n")

    # Step 2: Collect tokens
    click.echo("  Step 2: Copy the bot token from OAuth & Permissions.")
    click.echo("  In Basic Information, generate an app-level token with connections:write.\n")

    bot_token = click.prompt("  Bot Token (xoxb-...)", hide_input=True).strip()
    if not bot_token.startswith("xoxb-"):
        click.echo("Error: Bot token should start with 'xoxb-'", err=True)
        raise SystemExit(1)

    app_token = click.prompt("  App Token (xapp-...)", hide_input=True).strip()
    if not app_token.startswith("xapp-"):
        click.echo("Error: App token should start with 'xapp-'", err=True)
        raise SystemExit(1)

    # Step 3: Test connectivity
    try:
        from slack_sdk import WebClient

        client = WebClient(token=bot_token)
        auth = client.auth_test()
        team = auth.get("team", "unknown")
        bot_user = auth.get("user", "unknown")
        click.echo(f'\n  Connected to workspace "{team}"')
        click.echo(f"  Bot user: @{bot_user}\n")

        # Hint about setting a profile photo
        icon_path = Path(__file__).resolve().parent / "assets" / "sandstorm-icon.png"
        if icon_path.exists():
            click.echo("  Tip: Set a bot icon at your app's Basic Information page:")
            click.echo("  https://api.slack.com/apps → Display Information → App Icon")
            click.echo(f"  Icon bundled at: {icon_path}\n")
    except ImportError:
        click.echo(
            "\n  The Slack SDK is unavailable. Skipped the connection check.",
            err=True,
        )
        click.echo("  Run uv sync --extra slack.\n", err=True)
    except Exception:
        click.echo("\n  Could not verify the bot token. Check it with ds slack verify.", err=True)

    click.echo("  Signing secret is only needed for HTTP mode. Press Return to skip.")
    signing_secret = click.prompt(
        "  Signing Secret", hide_input=True, default="", show_default=False
    ).strip()
    if signing_secret and len(signing_secret) < 32:
        click.echo(
            f"  Warning: signing secret looks short ({len(signing_secret)} chars). "
            "If Slack rejects requests, double-check.",
            err=True,
        )

    # Save to .env
    env_path = str(Path.cwd() / ".env")
    settings = {"SLACK_BOT_TOKEN": bot_token, "SLACK_APP_TOKEN": app_token}
    if signing_secret:
        settings["SLACK_SIGNING_SECRET"] = signing_secret
    settings["SANDSTORM_SLACK_SEARCH"] = "1" if search else "0"
    settings["SANDSTORM_SLACK_BRAIN"] = "1" if brain else "0"
    for key, value in settings.items():
        set_key(env_path, key, value)
    os.chmod(env_path, 0o600)
    click.echo(f"  Saved {', '.join(settings)} to .env\n")
    click.echo("  Run ds slack verify to check the installed scopes and transport.")

    if click.confirm("  Start the bot now?", default=True):
        os.environ.update(settings)
        click.echo()
        _do_slack_start_socket()


@slack.command("verify")
@click.option("--http", is_flag=True, help="Check HTTP even when a Socket Mode token is set.")
def slack_verify(http: bool) -> None:
    """Verify bot auth and granted scopes, then check local transport settings."""
    load_dotenv()
    from .doctor import Check, _probe_slack, print_check_table

    slack_token = os.environ.get("SLACK_BOT_TOKEN", "")
    if not slack_token:
        missing = Check(
            name="SLACK_BOT_TOKEN",
            passed=False,
            detail="not set",
            hint="run `ds slack setup` or set SLACK_BOT_TOKEN in .env",
        )
        print_check_table([missing], header="Slack preflight")
        raise SystemExit(1)

    if not print_check_table(_probe_slack(slack_token, http=http), header="Slack preflight"):
        raise SystemExit(1)


@slack.command("start")
@click.option("--http", "use_http", is_flag=True, help="Use HTTP mode instead of Socket Mode.")
@click.option("--host", default="0.0.0.0", help="Bind address (HTTP mode).")
@click.option("--port", "-p", default=3000, type=int, help="Bind port (HTTP mode).")
def slack_start(use_http: bool, host: str, port: int) -> None:
    """Start the Slack bot."""
    load_dotenv()

    logging.basicConfig(
        level=logging.INFO,
        format=_LOG_FORMAT,
        datefmt=_LOG_DATEFMT,
        stream=sys.stderr,
    )

    if use_http:
        try:
            from .slack import run_http_mode

            run_http_mode(host=host, port=port)
        except ImportError as exc:
            raise click.ClickException("Install Slack with uv sync --extra slack.") from exc
        except (RuntimeError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
    else:
        _do_slack_start_socket()


def _do_slack_start_socket() -> None:
    """Start the Slack bot in Socket Mode."""
    try:
        from .slack import run_socket_mode

        run_socket_mode()
    except ImportError as exc:
        raise click.ClickException("Install Slack with uv sync --extra slack.") from exc
    except (RuntimeError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    except KeyboardInterrupt as exc:
        click.echo("Interrupted.", err=True)
        raise SystemExit(130) from exc
