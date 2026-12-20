"""Configure project integrations and persist project settings."""

import json
import os
import re
from pathlib import Path

import click
from dotenv import dotenv_values, set_key

from .config import _get_config_path, mcp_server_allowed
from .config import load_project_dotenv as load_dotenv
from .toolpacks import (
    ToolpackDefinition,
    clone_mcp_server_config,
    list_toolpacks,
    resolve_toolpack,
)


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
    config = None
    error = None
    if _get_config_path().exists():
        try:
            _, config = _load_project_config_for_editing()
        except click.ClickException as exc:
            error = str(exc)
    click.echo("Available toolpacks:\n")
    for toolpack in list_toolpacks():
        click.echo(f"  {toolpack.slug:18s} {toolpack.description}")
        click.echo(f"  {'env vars:':18s} {', '.join(toolpack.required_env_vars)}")
        click.echo(f"  {'status:':18s} {_toolpack_status(config, toolpack)}")
        click.echo()
    if error:
        click.echo(f"Note: current sandstorm.json status unavailable ({error}).", err=True)


def get_env_value(name: str) -> str:
    """Return a trimmed environment value or an empty string."""
    return os.environ.get(name, "").strip()


def read_env_values(path: Path) -> dict[str, str]:
    """Read a dotenv file into trimmed string values."""
    if not path.is_file():
        return {}
    return {
        key: value.strip() if isinstance(value, str) else ""
        for key, value in dotenv_values(path).items()
    }


def upsert_env_file(path: Path, name: str, value: str) -> bool:
    """Keep actual values in .env and write only empty placeholders to .env.example."""
    private = path.name == ".env"
    sanitized = value.replace("\r", " ").replace("\n", " ") if private else ""
    try:
        if private and path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o077:
            path.chmod(0o600)
        if read_env_values(path).get(name) == sanitized:
            return False
        set_key(path, name, sanitized, quote_mode="always" if private else "never")
        return True
    except OSError as exc:
        raise click.ClickException(f"Cannot update {path}. Check file permissions.") from exc


def _resolve_toolpack_env_vars(toolpack: ToolpackDefinition) -> dict[str, str]:
    """Resolve required env vars for a bundled toolpack."""
    values: dict[str, str] = {}
    project_env = read_env_values(Path.cwd() / ".env")
    for name in toolpack.required_env_vars:
        value = project_env.get(name, "") or get_env_value(name)
        if not value:
            value = click.prompt(name, type=str, hide_input=True).strip()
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
        # Reinstalling a server or rotating a key must keep the owner's narrower policy.
        if existing is None and not mcp_server_allowed(server_name, allowed_tools):
            allowed_tools.extend(toolpack.allowed_tools)

    return changed


@click.command()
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
        "Configure an MCP server with --package and optional --env / --arg / --runtime. "
        "Custom servers leave allowed_tools unchanged."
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
    """Add a toolpack or configure an MCP server with --custom."""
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
        config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")

    env_path = Path.cwd() / ".env"
    example_path = Path.cwd() / ".env.example"
    env_files_changed = False
    for name, value in env_values.items():
        env_files_changed |= upsert_env_file(env_path, name, value)
        env_files_changed |= upsert_env_file(example_path, name, "")

    server_name = toolpack.mcp_server_name
    if not mcp_server_allowed(server_name, config.get("allowed_tools")):
        click.echo(
            f"Configured {server_name} in {config_path.name}. Its tools are disabled.\n"
            f'Add "mcp__{server_name}__<tool>" to the allowed_tools list in {config_path.name}. '
            "Replace <tool> with the exact tool name you want to permit."
        )
    elif config_changed:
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
    elif env_values:
        click.echo(".env and .env.example already match.")
