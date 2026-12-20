"""Registration and delivery contracts for E2B lifecycle webhooks."""

import base64
import hashlib
import hmac
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.client import HTTPException
from urllib.parse import SplitResult, quote, urlsplit

from e2b import ConnectionConfig
from pydantic import AliasChoices, AliasPath, BaseModel, Field


def api_url(path: str) -> str:
    """Resolve the same E2B endpoint as sandbox creation, after loading project settings."""
    return f"{ConnectionConfig().api_url.rstrip('/')}/{path.lstrip('/')}"


def _webhook_endpoint() -> str:
    return api_url("/events/webhooks")


class LifecycleEvent(BaseModel):
    """Webhook deliveries use snake case. Older clients send the REST field names."""

    type: str = Field(min_length=1)
    sandbox_id: str = Field(min_length=1, validation_alias=AliasChoices("sandbox_id", "sandboxId"))
    request_id: str = Field(
        default="unknown",
        validation_alias=AliasChoices(
            AliasPath("event_data", "sandbox_metadata", "request_id"),
            AliasPath("eventData", "sandbox_metadata", "request_id"),
        ),
    )


def webhook_signature(secret: str, body: bytes) -> str:
    """Match https://docs.e2b.dev/sandbox/lifecycle-events-webhooks on the raw body."""
    digest = hashlib.sha256(secret.encode() + body).digest()
    return base64.b64encode(digest).decode("ascii").rstrip("=")


def verify_webhook_signature(secret: str, body: bytes, signature: str) -> bool:
    if not signature.isascii():
        return False
    if hmac.compare_digest(signature, webhook_signature(secret, body)):
        return True
    # Older Sandstorm clients sent a hex HMAC, optionally prefixed with sha256=.
    legacy = signature.removeprefix("sha256=")
    return len(legacy) == 64 and hmac.compare_digest(
        legacy, hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    )


class E2BApiError(RuntimeError):
    """Raised when the E2B webhook API returns an error or is unreachable."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


def webhook_request(
    method: str,
    path: str,
    api_key: str,
    data: dict | None = None,
    *,
    endpoint: str | None = None,
) -> dict | list | None:
    """Make a request to the E2B webhook API.

    Raises E2BApiError on HTTP errors or connection failures.
    """
    url = (endpoint or _webhook_endpoint()) + path
    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        # Error bodies can echo registration URLs and secrets.
        exc.close()
        hint = {
            401: "Check E2B_API_KEY.",
            409: "Inspect existing registrations with ds webhook list.",
            429: "Try again later.",
        }.get(exc.code, "Check your webhook settings.")
        raise E2BApiError(f"E2B API returned HTTP {exc.code}. {hint}", exc.code) from exc
    except (OSError, HTTPException) as exc:
        raise E2BApiError("Could not reach the E2B API. Check the connection.") from exc
    except ValueError as exc:
        raise E2BApiError("Expected a JSON response from the E2B API.") from exc


@dataclass(frozen=True)
class WebhookRegistration:
    """Keep cleanup bound to the creating project across configuration reloads."""

    id: str
    api_key: str = field(repr=False)
    endpoint: str = field(default_factory=_webhook_endpoint, repr=False)

    def delete(self) -> None:
        webhook_request(
            "DELETE", "/" + quote(self.id, safe=""), self.api_key, endpoint=self.endpoint
        )


def parse_callback(url: str) -> SplitResult:
    """Validate a receiver address before registration, display or test delivery."""
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.port == 0
            or parts.fragment
        ):
            raise ValueError
        return parts
    except ValueError as exc:
        raise E2BApiError("URL must use http:// or https:// with a host and no fragment.") from exc


def register_webhook(api_key: str, url: str, secret: str, *, name: str) -> WebhookRegistration:
    """Register one lifecycle receiver from a base URL or the full callback path."""
    parts = parse_callback(url)
    path = parts.path.rstrip("/")
    if not path.endswith("/webhooks/e2b"):
        path += "/webhooks/e2b"
    payload = {
        "name": name,
        "url": parts._replace(path=path).geturl(),
        "enabled": True,
        "signatureSecret": secret,
        "events": [
            "sandbox.lifecycle.created",
            "sandbox.lifecycle.updated",
            "sandbox.lifecycle.killed",
        ],
    }
    endpoint = _webhook_endpoint()
    result = webhook_request("POST", "", api_key, payload, endpoint=endpoint)
    webhook_id = result.get("id") if isinstance(result, dict) else None
    if not isinstance(webhook_id, str) or not webhook_id:
        raise E2BApiError("E2B returned no webhook ID. Check ds webhook list before retrying.")
    return WebhookRegistration(webhook_id, api_key, endpoint)
