"""Tests for the Slack events route (slack_routes.py)."""

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from sandstorm.main import app

client = TestClient(app)

ENDPOINT = "/slack/events"


class TestSlackEventsGate:
    def test_returns_503_without_bot_token(self, monkeypatch):
        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
        resp = client.post(ENDPOINT, json={"type": "event_callback"})
        assert resp.status_code == 503
        assert "SLACK_BOT_TOKEN" in resp.json()["error"]


class TestSlackEventsRetry:
    def test_requires_signing_secret_even_on_retry(self, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
        monkeypatch.delenv("SLACK_SIGNING_SECRET", raising=False)
        resp = client.post(
            ENDPOINT,
            json={"type": "event_callback"},
            headers={"X-Slack-Retry-Num": "1"},
        )
        assert resp.status_code == 503
        assert "SLACK_SIGNING_SECRET" in resp.json()["error"]

    def test_unsigned_retry_reaches_signature_verification(self, monkeypatch):
        pytest.importorskip("slack_bolt")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "test-secret")
        monkeypatch.setattr("sandstorm.slack_routes._handler", None)
        resp = client.post(
            ENDPOINT,
            json={"type": "event_callback", "event_id": "Ev1"},
            headers={"X-Slack-Retry-Num": "1"},
        )
        assert resp.status_code == 401


class TestSlackEventsDelegation:
    def test_delegates_to_handler(self, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "test-secret")
        monkeypatch.setattr("sandstorm.slack_routes._slack_installed", lambda: True)

        mock_handler = AsyncMock()
        mock_handler.handle = AsyncMock(return_value={"ok": True})

        body = {"type": "event_callback"}

        with patch("sandstorm.slack_routes._get_handler", return_value=mock_handler):
            resp = client.post(ENDPOINT, json=body)

        assert resp.status_code == 200
        mock_handler.handle.assert_called_once()
