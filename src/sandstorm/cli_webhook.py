"""Register, list and test E2B lifecycle webhooks."""

import json
import os
import secrets
import urllib.error
import urllib.request
from pathlib import Path

import click

from .cli_project import upsert_env_file
from .config import load_project_dotenv as load_dotenv
from .e2b_api import E2BApiError, webhook_request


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


@click.group()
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
@click.option("--no-save", is_flag=True, help="Skip .env. A newly generated secret is shown once.")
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
    generated = not secret
    if not secret:
        secret = secrets.token_hex(32)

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
    # Some responses include the submitted signature secret.
    details = json.dumps(result, indent=2).replace(json.dumps(secret), '"[redacted]"')
    click.echo(f"Webhook registered: {details}")

    if not no_save:
        upsert_env_file(Path.cwd() / ".env", "SANDSTORM_WEBHOOK_SECRET", secret)
        click.echo("Saved SANDSTORM_WEBHOOK_SECRET to .env", err=True)
    elif generated:
        click.echo(f"Save this generated secret now. It is shown once.\n{secret}", err=True)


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
