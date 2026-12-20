"""Tests for the E2B webhook endpoint and auto-registration helpers."""

import hashlib
import hmac
import json
import logging
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import sandstorm.main as main_mod
from sandstorm.cli import cli
from sandstorm.main import app

client = TestClient(app)


class TestWebhookEndpoint:
    def test_signed_lifecycle_delivery_keeps_original_bytes_and_metadata(
        self, monkeypatch, caplog
    ):
        # Fixed reference generated with the Node example in E2B's lifecycle webhook docs.
        monkeypatch.setattr(main_mod, "_WEBHOOK_SECRET", "example-only")
        body = (
            '{"version":"v2", "type":"sandbox.lifecycle.killed", "sandbox_id":"vm-1", '
            '"event_data":{"sandbox_metadata":{"request_id":"případ-1"}}}'
        ).encode()
        headers = {"e2b-signature": "v3n1cGNNHeQ5hm4brOV70vt+qPHOqkfbGLBIIhnN/dA"}
        with caplog.at_level(logging.INFO, logger="sandstorm.main"):
            result = client.post("/webhooks/e2b", content=body, headers=headers)
        assert result.status_code == 200
        assert (
            "[případ-1] E2B lifecycle event: sandbox.lifecycle.killed sandbox=vm-1" in caplog.text
        )
        assert (
            client.post("/webhooks/e2b", content=body + b"\n", headers=headers).status_code == 401
        )

    @pytest.mark.parametrize("body", [b"null", b"[]", b'{"type":{},"sandbox_id":"s"}', b"\xff"])
    def test_invalid_event_returns_bad_request(self, body):
        assert client.post("/webhooks/e2b", content=body).status_code == 400

    def test_cli_generates_a_signed_e2b_event(self, monkeypatch):
        monkeypatch.setenv("SANDSTORM_WEBHOOK_SECRET", "test-secret")
        monkeypatch.setattr(main_mod, "_WEBHOOK_SECRET", "test-secret")
        with patch("urllib.request.urlopen") as post:
            response = post.return_value.__enter__.return_value
            response.status, response.read.return_value = 200, b"ok"
            result = CliRunner().invoke(
                cli, ["webhook", "test", "https://example.org/webhooks/e2b"]
            )
        assert result.exit_code == 0, result.output
        assert "test-secret" not in result.output
        request = post.call_args.args[0]
        assert json.loads(request.data)["sandbox_id"] == "test-sandbox-000"
        assert len(request.headers["E2b-signature"]) == 43
        delivery = client.post("/webhooks/e2b", content=request.data, headers=request.headers)
        assert delivery.status_code == 200

    def test_webhook_valid_payload(self):
        payload = {"type": "sandbox.lifecycle.created", "sandboxId": "abc"}
        response = client.post("/webhooks/e2b", json=payload)
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

    def test_webhook_invalid_json(self):
        response = client.post(
            "/webhooks/e2b",
            content=b"not json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 400
        assert "invalid JSON" in response.json()["error"]

    def test_webhook_invalid_signature(self, monkeypatch):
        monkeypatch.setattr(main_mod, "_WEBHOOK_SECRET", "testsecret")
        payload = {"type": "sandbox.lifecycle.created", "sandboxId": "abc"}
        response = client.post(
            "/webhooks/e2b",
            json=payload,
            headers={"e2b-signature": "sha256=bad"},
        )
        assert response.status_code == 401
        assert "invalid signature" in response.json()["error"]

    def test_webhook_valid_signature(self, monkeypatch):
        secret = "testsecret"
        monkeypatch.setattr(main_mod, "_WEBHOOK_SECRET", secret)
        body = json.dumps({"type": "sandbox.lifecycle.created", "sandboxId": "abc"})
        sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
        response = client.post(
            "/webhooks/e2b",
            content=body.encode(),
            headers={
                "Content-Type": "application/json",
                "e2b-signature": f"sha256={sig}",
            },
        )
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


class TestAutoRegisterWebhook:
    def test_auto_register_skipped_without_config(self, monkeypatch):
        monkeypatch.setattr(main_mod, "load_sandstorm_config", lambda: None)
        result = main_mod._auto_register_webhook()
        assert result is None

    def test_auto_register_skipped_without_api_key(self, monkeypatch):
        monkeypatch.setattr(
            main_mod,
            "load_sandstorm_config",
            lambda: {"webhook_url": "http://localhost:8000"},
        )
        monkeypatch.delenv("E2B_API_KEY", raising=False)
        result = main_mod._auto_register_webhook()
        assert result is None
