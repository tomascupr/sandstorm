"""First-run experience, local projects and CLI command registration."""

import asyncio
import json
import os
import shlex
import sys
import urllib.request
from datetime import UTC, datetime
from difflib import get_close_matches
from pathlib import Path

import click

from . import __version__
from .cli_demo import demo
from .cli_files import output_directory
from .cli_project import add, get_env_value, read_env_values, upsert_env_file
from .cli_runs import _cli_request, _run_cli_agent, cancel, query, replay
from .cli_slack import slack
from .cli_webhook import webhook
from .config import _PROVIDER_ENV_KEYS, load_sandstorm_config
from .config import load_project_dotenv as load_dotenv
from .starter_catalog import (
    StarterDefinition,
    list_starters,
    resolve_starter,
    scaffold_files,
)
from .triggers import TriggerDefinition, load_triggers, render_prompt


class _DefaultQueryGroup(click.Group):
    """Keep shorthand prompts without billing an obvious command typo."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if len(args) == 1 and args[0] in {"help", "version"}:
            args = ["--" + args[0]]
        elif args and args[0] not in self.commands and not args[0].startswith("-"):
            word = args[0]
            if word.isascii() and word.isalpha() and not ctx.resilient_parsing:
                match = get_close_matches(word.lower(), self.commands, n=1, cutoff=0.8)
                if match:
                    raise click.UsageError(
                        f"Did you mean 'ds {match[0]}'? No task was started. "
                        f"Use 'ds query {word}' to send that word as a prompt.",
                        ctx,
                    )
            args.insert(0, "query")
        return super().parse_args(ctx, args)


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


def _resolve_init_env_values(env_file: Path | None = None) -> tuple[dict[str, str], list[str]]:
    """Match the settings available after entering the new project directory."""
    from .models import resolve_provider

    env = os.environ if env_file is None else {**read_env_values(env_file), **os.environ}
    values: dict[str, str] = {}
    missing: list[str] = []

    e2b_api_key = env.get("E2B_API_KEY", "").strip()
    if e2b_api_key:
        values["E2B_API_KEY"] = e2b_api_key
    else:
        missing.append("E2B_API_KEY")

    try:
        _, settings, required = resolve_provider(env=env)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    values.update(settings)
    for name in _PROVIDER_ENV_KEYS:
        if value := env.get(name, "").strip():
            values[name] = value
    return values, [*missing, *required]


def _uses_default_openrouter_base_url(env_values: dict[str, str], missing: list[str]) -> bool:
    """Return True when init will write the default OpenRouter Anthropic-compatible URL."""
    return (
        not get_env_value("ANTHROPIC_BASE_URL")
        and env_values.get("ANTHROPIC_BASE_URL") == "https://openrouter.ai/api"
        and ("OPENROUTER_API_KEY" in env_values or "OPENROUTER_API_KEY" in missing)
    )


def _maybe_prompt_for_env_file(destination: Path) -> tuple[bool, list[str]]:
    """Prompt for missing provider settings and optionally write .env."""
    env_path = destination / ".env"
    env_values, missing = _resolve_init_env_values()
    if not missing:
        return False, []

    if _uses_default_openrouter_base_url(env_values, missing):
        click.echo("Using default OpenRouter base URL: https://openrouter.ai/api")

    click.echo("\nSet up your provider and E2B. Input is hidden.")
    click.echo("Press Return to finish later without saving credentials.\n")
    for name in sorted(missing, key=lambda key: key == "E2B_API_KEY"):
        value = click.prompt(name, hide_input=True, default="", show_default=False).strip()
        if not value:
            click.echo("Skipped .env setup because a setting was left blank.", err=True)
            return False, missing
        env_values[name] = value

    for name, value in env_values.items():
        if value:
            upsert_env_file(env_path, name, value)
    return True, []


def _print_init_next_steps(
    destination: Path, starter: StarterDefinition, env_written: bool, missing: list[str]
) -> None:
    """Print concise next steps after scaffolding."""
    click.echo(f"\nInitialized {starter.slug} in {destination}.")
    if env_written:
        click.echo("Wrote .env with your provider settings.")
    click.echo("\nNext steps")
    click.echo(f"  cd {shlex.quote(str(destination))}")
    if missing:
        if not (destination / ".env").exists():
            click.echo("  # Create .env using .env.example as a guide.")
        click.echo("  # Set " + ", ".join(missing) + " in .env or your shell.")
    click.echo("  ds doctor")
    click.echo("  # Run a live task using your model provider and E2B.")
    click.echo(f"  {starter.next_step_command}")


@click.group(cls=_DefaultQueryGroup)
@click.version_option(version=__version__, prog_name="sandstorm")
def cli() -> None:
    """Run an AI teammate in Slack or from your terminal.

    \b
    Try it offline
      ds demo                   Preview a Slack decision. No keys required.
      ds demo --prompt          Inspect the exact request.

    \b
    Start a local project
      ds init                   Choose a starter and set up credentials.
      cd general-assistant      Enter the default starter directory.
      ds doctor                 Check project settings and connected services.
      ds "Draft a launch plan"  Run a live task in an E2B sandbox.

    \b
    Chat in Slack
      ds slack setup            Create an app and save tokens.
      ds slack verify           Check installed permissions.
      ds slack start            Start the bot in Socket Mode.

    Live tasks use E2B and a model provider and can incur charges.
    """


for command in (add, cancel, demo, query, replay, slack, webhook):
    cli.add_command(command)
cli.add_command(query, name="run")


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
    """Create a project from a starter.

    Run ds init for guided setup. Pass a starter name to create its files
    without prompts. Use ds init --list to see available starters.
    """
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
    # Do not load the caller's .env. The next command runs inside the destination.
    env_file = destination / ".env"
    if env_file.exists():
        click.echo("Kept the destination's existing .env file.")
        env_written = False
        _, missing = _resolve_init_env_values(env_file)
    elif interactive:
        env_written, missing = _maybe_prompt_for_env_file(destination)
    else:
        env_written = False
        _, missing = _resolve_init_env_values()
    if starter.required_env_vars:
        available = {**read_env_values(env_file), **os.environ}
        missing.extend(
            key for key in starter.required_env_vars if not available.get(key, "").strip()
        )
    _print_init_next_steps(destination, starter, env_written, missing)


@cli.command()
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation prompt.")
def upgrade(yes: bool) -> None:
    """Check PyPI and upgrade the installed CLI in its Python environment.

    For a source checkout, update the checkout and run uv sync --locked
    with your chosen extras. This command never rebuilds an E2B template.
    """
    import importlib.metadata
    import shutil
    import subprocess

    def installed_version() -> str:
        try:
            return importlib.metadata.version("duvo-sandstorm")
        except importlib.metadata.PackageNotFoundError as exc:
            raise click.ClickException(
                "duvo-sandstorm is not installed from a distribution."
            ) from exc

    current = installed_version()
    try:
        with urllib.request.urlopen(
            "https://pypi.org/pypi/duvo-sandstorm/json", timeout=10
        ) as resp:
            data = json.load(resp)
        latest = data["info"]["version"]
        if not isinstance(latest, str) or not latest:
            raise ValueError
    except OSError as exc:
        raise click.ClickException(f"Could not query PyPI ({exc}).") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise click.ClickException("PyPI response missing version info.") from exc

    click.echo(f"Installed: {current}")
    click.echo(f"Latest:    {latest}")
    if current == latest:
        click.echo("Already up to date.")
        return

    release_info = data.get("releases", {}).get(latest, [])
    if release_info:
        click.echo(f"Released:  {release_info[0].get('upload_time_iso_8601', '?')}")

    click.echo(f"Python:    {sys.executable}")
    if not yes and not click.confirm(
        "Upgrade this environment to a compatible release?", default=True
    ):
        click.echo("Cancelled.")
        return

    # A different virtual environment may be active when ds is on PATH.
    uv = shutil.which("uv")
    installer = (
        [uv, "pip", "install", "--python", sys.executable]
        if uv
        else [sys.executable, "-m", "pip", "install"]
    )
    cmd = [*installer, "--upgrade", f"duvo-sandstorm>={current}"]
    click.echo(f"Running: {shlex.join(cmd)}")
    try:
        result = subprocess.run(cmd, check=False)
    except OSError as exc:
        raise click.ClickException(f"Could not start the installer ({exc}).") from exc
    if result.returncode:
        click.echo(f"Error: upgrade failed (exit {result.returncode}).", err=True)
        raise SystemExit(result.returncode)

    importlib.invalidate_caches()
    installed = installed_version()
    if installed == current:
        click.echo(f"No upgrade installed. Still running duvo-sandstorm {current}.")
    else:
        click.echo(f"Upgraded duvo-sandstorm {current} -> {installed}")
        click.echo("Run ds doctor to check your setup.")


@cli.command()
@click.option(
    "--deep",
    is_flag=True,
    help="Also spin up a throwaway E2B sandbox and run a command (costs E2B credits).",
)
def doctor(deep: bool) -> None:
    """Check project settings, provider, sandbox and Slack status.

    Checks enabled MCP settings locally and contacts configured services.
    Use --deep to test sandbox execution.
    """
    load_dotenv()
    from .doctor import print_check_table, run_checks

    try:
        results = asyncio.run(run_checks(deep=deep))
    except KeyboardInterrupt as exc:
        raise SystemExit(130) from exc

    if not print_check_table(results, header="Sandstorm preflight"):
        raise SystemExit(1)


@cli.group()
def trigger() -> None:
    """List and test Sandstorm triggers defined in sandstorm.json."""


def _project_triggers() -> list[TriggerDefinition]:
    """Read trigger definitions without loading credentials or contacting services."""
    try:
        config = load_sandstorm_config()
        if config is None:
            raise click.ClickException("No sandstorm.json in the current directory.")
        return load_triggers(config)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


@trigger.command("list")
def trigger_list() -> None:
    """List configured triggers and the next scheduled run in UTC."""
    triggers = _project_triggers()
    if not triggers:
        click.echo("No triggers defined.")
        return

    now = datetime.now(UTC)
    click.echo(f"{'Name':<24} {'Type':<8} {'Details':<40} Next fire")
    click.echo("-" * 90)
    for item in triggers:
        if item.type == "cron":
            details = item.schedule or ""
            scheduled = item.next_fire(now)
            when = scheduled.strftime("%Y-%m-%d %H:%M:%S UTC") if scheduled else "finished"
        elif item.type == "webhook":
            secret = "secret-required" if item.secret else "OPEN (no secret)"
            details = f"{item.path} ({secret})"
            when = "on-demand"
        else:
            channels = ",".join(item.channels) or "<any channel>"
            details = f":{item.emoji}: in {channels}"
            when = "on-reaction"
        click.echo(f"{item.name:<24} {item.type:<8} {details:<40} {when}")


def _trigger_preview(trigger: TriggerDefinition, fixture: Path | None) -> str:
    """Render the same trigger prompt as an incoming event, without contacting any service."""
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
@output_directory
@click.option("--dry-run", is_flag=True, help="Preview the trigger prompt offline, without keys.")
@click.option(
    "--fixture",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON event data for a webhook or reaction preview. Requires --dry-run.",
)
def trigger_test(name: str, dry_run: bool, fixture: Path | None, output_dir: Path | None) -> None:
    """Run NAME directly with live tools, or use --dry-run to preview the template."""
    if fixture is not None and not dry_run:
        raise click.UsageError("--fixture requires --dry-run.")
    if dry_run and output_dir is not None:
        raise click.UsageError("--output-dir requires a live run. Omit it for a preview.")
    triggers = _project_triggers()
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
    _run_cli_agent(request, f"trigger-{match.name}", json_output=False, output_dir=output_dir)
