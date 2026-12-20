"""Preflight checks for Sandstorm deployments — `ds doctor`.

Runs a small, ordered sequence of checks and prints a colored table. The most
common first-run failures (missing keys, bad credentials, unreachable E2B,
stale Slack scopes) each produce a specific fix hint so a user can unblock
themselves without reading docs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class Check:
    name: str
    passed: bool
    detail: str
    hint: str = ""


def print_check_table(checks: list[Check], header: str = "Preflight") -> bool:
    """Print a colored ✓/✗ table to stdout. Returns True when every check passed."""
    import click

    all_passed = True
    click.echo(f"\n{header}:\n")
    for check in checks:
        icon = click.style("✓", fg="green") if check.passed else click.style("✗", fg="red")
        click.echo(f"  {icon}  {check.name.ljust(30)}  {check.detail}")
        if not check.passed:
            all_passed = False
            if check.hint:
                click.echo(f"        {click.style('fix:', fg='yellow')} {check.hint}")
    click.echo()
    return all_passed


def _check_project() -> Check:
    """Check the default task locally, without connecting to any MCP server."""
    from .config import load_sandstorm_config, resolve_mcp_servers

    try:
        project = load_sandstorm_config()
        if project is None:
            return Check("Project", True, "Built-in defaults (no sandstorm.json)")
        servers = resolve_mcp_servers(
            project.get("mcp_servers"), allowed_tools=project.get("allowed_tools")
        )
    except ValueError as exc:
        return Check("sandstorm.json", False, str(exc), "Check the project file and its .env.")
    count = len(servers or {})
    detail = f"{count} enabled MCP {'server' if count == 1 else 'servers'} (configuration only)"
    return Check("sandstorm.json", True, detail)


async def run_checks(*, deep: bool = False) -> list[Check]:
    """Return an ordered list of checks.

    `deep=True` adds a throwaway-sandbox probe (spins up an E2B sandbox, runs
    `echo hello`, tears down). That costs E2B credits and ~10s, so it's opt-in.
    """
    checks: list[Check] = []

    # Resolve the same provider as the runner. Only direct Anthropic has
    # a credential probe here. Other checks validate configuration locally.
    from .models import resolve_provider

    try:
        provider, settings, missing = resolve_provider()
    except ValueError as exc:
        checks.append(Check("Provider credentials", False, str(exc)))
    else:
        checks.append(
            Check(
                name="Provider credentials",
                passed=not missing,
                detail=provider if provider == "anthropic" else f"{provider} (configuration only)",
                hint=f"Set {', '.join(missing)}. See docs/multi-llm.md." if missing else "",
            )
        )
        if provider == "anthropic" and not missing:
            ok, msg = _probe_anthropic(settings["ANTHROPIC_API_KEY"])
            checks.append(
                Check(
                    name="Anthropic /v1/models",
                    passed=ok,
                    detail=msg,
                    hint="Verify ANTHROPIC_API_KEY and API connectivity." if not ok else "",
                )
            )

    checks.append(_check_project())

    e2b_key = os.environ.get("E2B_API_KEY", "")
    if not e2b_key:
        checks.append(
            Check(
                name="E2B credentials",
                passed=False,
                detail="E2B_API_KEY not set",
                hint="Get a key at e2b.dev/dashboard and set E2B_API_KEY in .env.",
            )
        )
    else:
        ok, msg = await _probe_e2b(e2b_key)
        checks.append(
            Check(
                name="E2B credentials",
                passed=ok,
                detail=msg,
                hint=(
                    "If this fails with 401, the E2B_API_KEY is invalid. If the"
                    " request times out, check your network / firewall."
                    if not ok
                    else ""
                ),
            )
        )

        if deep and ok:
            deep_check = await _probe_sandbox(e2b_key)
            checks.append(deep_check)

    slack_token = os.environ.get("SLACK_BOT_TOKEN", "")
    if slack_token:
        checks.extend(_probe_slack(slack_token))

    otel_endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    if otel_endpoint:
        ok, msg = _probe_url(otel_endpoint, timeout=3)
        checks.append(
            Check(
                name="OTel endpoint",
                passed=ok,
                detail=msg,
                hint=(
                    "OTel endpoint unreachable — check OTEL_EXPORTER_OTLP_ENDPOINT"
                    " and that your Langfuse/Phoenix/Langsmith instance is up."
                    if not ok
                    else ""
                ),
            )
        )

    return checks


def _probe_anthropic(key: str) -> tuple[bool, str]:
    """Cheap credential check: list models (GET, no token consumed)."""
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/models",
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.status == 200:
                return True, f"OK ({resp.status})"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"HTTP {exc.code}: {exc.reason}"
    except urllib.error.URLError as exc:
        return False, f"network: {exc.reason}"
    except OSError as exc:  # timeouts, DNS, etc.
        return False, f"unreachable: {exc}"


async def _probe_e2b(api_key: str) -> tuple[bool, str]:
    """Fetch one page. Constructing the E2B paginator alone makes no request."""
    from e2b import AsyncSandbox, AuthenticationException

    try:
        await AsyncSandbox.list(api_key=api_key, limit=1).next_items()
        return True, "OK"
    except AuthenticationException:
        return False, "invalid API key (401)"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


async def _probe_sandbox(api_key: str) -> Check:
    """Deep: spin up a sandbox, run echo, tear down. Costs a few seconds + credits."""
    from e2b import AsyncSandbox

    start = time.monotonic()
    sbx = None
    try:
        sbx = await AsyncSandbox.create(api_key=api_key, timeout=60)
        result = await sbx.commands.run("echo hello")
        duration = time.monotonic() - start
        ok = result.stdout.strip() == "hello"
        detail = f"{duration:.1f}s roundtrip" if ok else f"unexpected output: {result.stdout!r}"
        return Check(name="Sandbox echo roundtrip", passed=ok, detail=detail)
    except Exception as exc:
        return Check(
            name="Sandbox echo roundtrip",
            passed=False,
            detail=f"{type(exc).__name__}: {exc}",
            hint="E2B spin-up failed — check quota, region, or your network.",
        )
    finally:
        if sbx is not None:
            with contextlib.suppress(Exception):
                await sbx.kill()


def _probe_slack(bot_token: str, *, http: bool = False) -> list[Check]:
    """Verify the bot token + installed scopes via auth.test."""
    try:
        req = urllib.request.Request(
            "https://slack.com/api/auth.test",
            headers={"Authorization": f"Bearer {bot_token}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            scopes_header = resp.headers.get("x-oauth-scopes", "")
    except Exception as exc:
        return [
            Check(
                name="Slack auth.test",
                passed=False,
                detail=f"{type(exc).__name__}: {exc}",
                hint="Bot token probe failed — verify SLACK_BOT_TOKEN.",
            )
        ]

    if not data.get("ok"):
        return [
            Check(
                name="Slack auth.test",
                passed=False,
                detail=f"slack_err: {data.get('error', 'unknown')}",
                hint=(
                    "If error is invalid_auth, the bot token is wrong."
                    " If it's token_revoked, reinstall the app in your workspace."
                ),
            )
        ]

    checks = [
        Check(
            name="Slack auth.test",
            passed=True,
            detail=f"team={data.get('team')}, bot={data.get('bot_id')}",
        )
    ]

    from .slack_approvals import approval_tools
    from .slack_brain import brain_enabled, daily_limit, model_available
    from .slack_manifest import load_manifest
    from .slack_search import search_enabled

    try:
        scopes = load_manifest(search=search_enabled(), brain=brain_enabled())["oauth_config"][
            "scopes"
        ]
    except ImportError:
        checks.append(
            Check(
                name="Slack dependencies",
                passed=False,
                detail="missing Slack extra",
                hint="Install the Slack extra with uv sync --extra slack.",
            )
        )
        return checks
    actual = {part.strip() for part in scopes_header.split(",") if part.strip()}
    missing = sorted(set(scopes["bot"]) - set(scopes.get("bot_optional", [])) - actual)
    checks.append(
        Check(
            name="Slack bot scopes",
            passed=not missing,
            detail=("missing " + ", ".join(missing) if missing else "all required scopes granted")
            if scopes_header
            else "Slack did not return the scope header",
            hint="Review ds slack manifest, update the existing app and reinstall it.",
        )
    )

    if search_enabled():
        checks.append(
            Check(
                name="Public Slack search",
                passed=True,
                detail="optional scope granted"
                if "search:read.public" in actual
                else "optional scope missing, using thread and available knowledge",
            )
        )
    try:
        rules = approval_tools()
        limit = daily_limit()
    except ValueError as exc:
        checks.append(Check(name="Slack configuration", passed=False, detail=str(exc)))
    else:
        checks.append(
            Check(
                name="Tool approvals",
                passed=True,
                detail=f"{len(rules)} rule(s)" if rules else "off",
            )
        )
        if brain_enabled():
            checks.append(
                Check(
                    name="Company brain",
                    passed=not limit or model_available(),
                    detail=f"up to {limit} classifications per UTC day" if limit else "local only",
                    hint="Configure a brain model endpoint and key or set the daily limit to 0.",
                )
            )

    app_token = os.environ.get("SLACK_APP_TOKEN", "")
    if http or not app_token:
        valid = len(os.environ.get("SLACK_SIGNING_SECRET", "")) >= 32
        checks.append(
            Check(
                name="SLACK_SIGNING_SECRET",
                passed=valid,
                detail="HTTP" if valid else "missing or short",
                hint="Set the signing secret for HTTP, or set SLACK_APP_TOKEN for Socket Mode.",
            )
        )
    else:
        valid = app_token.startswith("xapp-")
        checks.append(
            Check(
                name="SLACK_APP_TOKEN format",
                passed=valid,
                detail="Socket Mode" if valid else "expected xapp-",
                hint="Create an app-level token with connections:write in Basic Information.",
            )
        )

    return checks


def _probe_url(url: str, timeout: int = 3) -> tuple[bool, str]:
    """HEAD-style reachability check for arbitrary URLs."""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, f"OK ({resp.status})"
    except urllib.error.HTTPError as exc:
        # HTTP errors still prove the endpoint is reachable
        return True, f"HTTP {exc.code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
