"""Register, list and test E2B lifecycle webhooks."""

import json
import os
import secrets
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

import click
from pydantic import BaseModel, ValidationError

from .cli_project import upsert_env_file
from .config import load_project_dotenv as load_dotenv
from .e2b_api import (
    E2BApiError,
    WebhookRegistration,
    parse_callback,
    register_webhook,
    webhook_request,
    webhook_signature,
)


def _get_e2b_api_key(explicit: str | None) -> str:
    """Resolve E2B API key from flag, env, or .env file."""
    key = explicit or os.environ.get("E2B_API_KEY", "")
    if not key:
        raise click.ClickException("E2B API key required (--e2b-api-key or E2B_API_KEY)")
    return key


class _WebhookRow(BaseModel):
    id: str
    name: str
    url: str
    enabled: bool

    def display(self) -> str:
        parts = parse_callback(self.url)
        host = parts.netloc.rsplit("@", 1)[-1]
        url = parts._replace(netloc=host, query="").geturl()
        return f"  {self.id}  {self.name:20s}  {url}  enabled={self.enabled}"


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
    secret = secret or os.environ.get("SANDSTORM_WEBHOOK_SECRET", "")
    generated = not secret
    if not secret:
        secret = secrets.token_hex(32)

    try:
        registration = register_webhook(api_key, url, secret, name="sandstorm")
    except E2BApiError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Webhook registered: {registration.id}")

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
    try:
        result = webhook_request("GET", "", api_key)
        rows = result if isinstance(result, list) else [result]
        lines = [_WebhookRow.model_validate(item).display() for item in rows]
    except E2BApiError as exc:
        raise click.ClickException(str(exc)) from exc
    except ValidationError:
        raise click.ClickException("E2B returned an invalid webhook list.") from None
    click.echo("\n".join(lines) or "No webhooks registered.")


@webhook.command("delete")
@click.argument("webhook_id")
@click.option("--e2b-api-key", default=None, help="E2B API key [env: E2B_API_KEY].")
def webhook_delete(webhook_id: str, e2b_api_key: str | None) -> None:
    """Delete an E2B webhook by ID."""
    load_dotenv()
    api_key = _get_e2b_api_key(e2b_api_key)
    try:
        WebhookRegistration(webhook_id, api_key).delete()
    except E2BApiError as exc:
        raise click.ClickException(str(exc)) from exc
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
    try:
        parse_callback(url)
    except E2BApiError as exc:
        raise click.ClickException(str(exc)) from exc
    secret = secret or os.environ.get("SANDSTORM_WEBHOOK_SECRET", "")

    payload = json.dumps(
        {
            "version": "v2",
            "type": "sandbox.lifecycle.test",
            "sandbox_id": "test-sandbox-000",
            "event_data": {"sandbox_metadata": {"request_id": "test0000"}},
        }
    ).encode()

    headers = {"Content-Type": "application/json"}
    if secret:
        headers["e2b-signature"] = webhook_signature(secret, payload)

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            click.echo(f"Webhook accepted the test event (HTTP {resp.status}).")
    except urllib.error.HTTPError as exc:
        exc.close()
        hint = " Check SANDSTORM_WEBHOOK_SECRET on both ends." if exc.code == 401 else ""
        raise click.ClickException(f"Webhook returned HTTP {exc.code}.{hint}") from exc
    except (OSError, HTTPException, ValueError) as exc:
        raise click.ClickException(
            "Could not reach the webhook. Check the URL and server."
        ) from exc
