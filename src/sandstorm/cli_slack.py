"""Configure the Slack app and run Socket Mode or HTTP delivery."""

import os
from pathlib import Path

import click
from dotenv import set_key

from .cli_runs import configure_logging
from .config import load_project_dotenv as load_dotenv


@click.group()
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

    configure_logging()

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
