"""Tests for the E2B webhook endpoint and auto-registration helpers."""

import asyncio
import hashlib
import hmac
import json
import logging
import urllib.error
from io import BytesIO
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
    @pytest.mark.parametrize("stage", ["startup", "running", "normal"])
    def test_deregisters_on_every_server_exit(self, stage, monkeypatch, caplog):
        monkeypatch.setattr(main_mod, "_WEBHOOK_SECRET", "")
        monkeypatch.setenv("SANDSTORM_WEBHOOK_SECRET", "test-secret")
        monkeypatch.setenv("E2B_API_KEY", "local-key")
        monkeypatch.setenv("E2B_API_URL", "https://sandbox.example.org/first")
        monkeypatch.setattr(
            main_mod, "load_sandstorm_config", lambda: {"webhook_url": "https://example.org"}
        )

        async def run_server():
            async with main_mod.lifespan(app):
                monkeypatch.setenv("E2B_API_KEY", "rotated")
                monkeypatch.setenv("E2B_API_URL", "https://sandbox.example.org/second")
                if stage == "running":
                    raise RuntimeError("interrupted")

        with (
            patch("urllib.request.urlopen") as send,
            patch("sandstorm.trigger_runtime.load_triggers", return_value=[]) as setup,
        ):
            send.return_value.__enter__.return_value.read.side_effect = [b'{"id":"example"}', b""]
            if stage == "startup":
                setup.side_effect = RuntimeError("interrupted")
            if stage == "normal":
                asyncio.run(run_server())
            else:
                with pytest.raises(RuntimeError, match="interrupted"):
                    asyncio.run(run_server())
        register, deregister = (call.args[0] for call in send.call_args_list)
        endpoint = "https://sandbox.example.org/first/events/webhooks"
        assert register.get_method() == "POST" and register.full_url == endpoint
        assert deregister.get_method() == "DELETE" and deregister.full_url == endpoint + "/example"
        assert (
            register.get_header("X-api-key") == deregister.get_header("X-api-key") == "local-key"
        )
        assert "SANDSTORM_WEBHOOK_SECRET" not in caplog.text

    def test_manual_and_automatic_registration_match_and_keep_settings_private(
        self, monkeypatch, caplog
    ):
        base = "https://service.example.org/team"
        url = f"{base}/webhooks/e2b"
        query = "?team=private-value"
        monkeypatch.setattr(main_mod, "_WEBHOOK_SECRET", "")
        monkeypatch.setenv("SANDSTORM_WEBHOOK_SECRET", "test-secret")
        monkeypatch.setenv("E2B_API_KEY", "test-sandbox")
        monkeypatch.setattr(
            main_mod, "load_sandstorm_config", lambda: {"webhook_url": url + "/" + query}
        )
        with patch("urllib.request.urlopen") as post:
            response = {"id": "test-id", "signatureSecret": "test-secret", "url": url + query}
            post.return_value.__enter__.return_value.read.return_value = json.dumps(
                response
            ).encode()
            result = CliRunner().invoke(cli, ["webhook", "register", base + query, "--no-save"])
            assert result.exit_code == 0 and "test-id" in result.output
            with caplog.at_level(logging.INFO, logger="sandstorm.main"):
                registration = main_mod._auto_register_webhook()
                assert registration.id == "test-id" and "test-sandbox" not in repr(registration)
        manual, automatic = (json.loads(call.args[0].data) for call in post.call_args_list)
        assert manual == {**automatic, "name": "sandstorm"}
        assert automatic["url"] == url + query and automatic["name"] == "sandstorm-auto"
        assert manual["signatureSecret"] == main_mod._WEBHOOK_SECRET == "test-secret"
        for value in ("test-sandbox", "test-secret", "private-value"):
            assert value not in result.output + caplog.text

    @pytest.mark.parametrize("failure", ["invalid", "empty", "no-id", "timeout", "conflict"])
    def test_failed_registration_is_actionable_and_does_not_save_a_secret(
        self, failure, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("E2B_API_KEY", "test-sandbox")
        with patch("urllib.request.urlopen") as post:
            if failure == "timeout":
                post.side_effect = TimeoutError("private-value")
            elif failure == "conflict":
                post.side_effect = urllib.error.HTTPError(
                    "https://example.org", 409, "conflict", {}, BytesIO(b"private-value")
                )
            else:
                body = {"invalid": b"private-value", "empty": b"", "no-id": b'{"ok":true}'}
                post.return_value.__enter__.return_value.read.return_value = body[failure]
            result = CliRunner().invoke(cli, ["webhook", "register", "https://example.org"])
        assert result.exit_code == 1 and "Error:" in result.stderr
        assert "test-sandbox" not in result.output and "private-value" not in result.output
        if failure == "conflict":
            assert "409" in result.stderr and "ds webhook list" in result.stderr
        assert not (tmp_path / ".env").exists()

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


@pytest.mark.parametrize("body", [[None], "unexpected", [{"name": None}], [{"id": "test"}, None]])
def test_cli_rejects_malformed_webhook_lists(monkeypatch, body):
    monkeypatch.setenv("E2B_API_KEY", "example")
    with patch("urllib.request.urlopen") as send:
        send.return_value.__enter__.return_value.read.return_value = json.dumps(body).encode()
        result = CliRunner().invoke(cli, ["webhook", "list"])
    assert result.exit_code == 1 and "invalid webhook list" in result.stderr
    assert result.stdout == ""


def test_cli_lists_only_public_fields_before_deleting_by_id(monkeypatch):
    monkeypatch.setenv("E2B_API_KEY", "example")
    row = {
        "id": "webhook-1",
        "name": "local",
        "url": "https://private:password@service.example.org/webhooks/e2b?value=hidden",
        "enabled": True,
        "signatureSecret": "sensitive",
    }
    with patch("urllib.request.urlopen") as send:
        send.return_value.__enter__.return_value.read.side_effect = [
            json.dumps([row]).encode(),
            b"",
            b"[]",
        ]
        runner = CliRunner()
        listing = runner.invoke(cli, ["webhook", "list"])
        deletion = runner.invoke(cli, ["webhook", "delete", "webhook-1"])
        empty = runner.invoke(cli, ["webhook", "list"])
    assert listing.exit_code == deletion.exit_code == empty.exit_code == 0
    assert "webhook-1" in listing.output and "service.example.org/webhooks/e2b" in listing.output
    assert all(
        value not in listing.output for value in ("private", "password", "hidden", "sensitive")
    )
    assert "webhook-1 deleted" in deletion.output and "No webhooks" in empty.output
    assert [call.args[0].get_method() for call in send.call_args_list] == ["GET", "DELETE", "GET"]
    assert send.call_args_list[1].args[0].full_url.endswith("/webhooks/webhook-1")


def test_cli_reports_a_timeout_without_printing_the_destination():
    with patch("urllib.request.urlopen", side_effect=TimeoutError("private")):
        result = CliRunner().invoke(cli, ["webhook", "test", "https://example.org/?value=private"])
    assert result.exit_code == 1 and "Error:" in result.stderr and "private" not in result.output
