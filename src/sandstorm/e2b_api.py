"""Registration and delivery contracts for E2B lifecycle webhooks."""

import base64
import hashlib
import hmac
import json
import urllib.error
import urllib.request

from e2b import ConnectionConfig
from pydantic import AliasChoices, AliasPath, BaseModel, Field


def api_url(path: str) -> str:
    """Resolve the same E2B endpoint as sandbox creation, after loading project settings."""
    return f"{ConnectionConfig().api_url.rstrip('/')}/{path.lstrip('/')}"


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
    method: str, path: str, api_key: str, data: dict | None = None
) -> dict | list | None:
    """Make a request to the E2B webhook API.

    Raises E2BApiError on HTTP errors or connection failures.
    """
    url = api_url(f"/events/webhooks{path}")
    headers = {"X-API-Key": api_key, "Content-Type": "application/json"}
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise E2BApiError(f"E2B API returned {exc.code}: {detail}", exc.code) from exc
    except urllib.error.URLError as exc:
        raise E2BApiError(f"Failed to reach E2B API: {exc.reason}") from exc
