import json
from unittest.mock import patch

from sandstorm import __version__
from sandstorm.e2b_api import webhook_request


def test_shallow_health_never_probes_e2b(client):
    with patch("urllib.request.urlopen") as probe:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}
    probe.assert_not_called()


def test_deep_health_closes_response_and_reports_errors(client):
    with patch("urllib.request.urlopen") as probe:
        response = client.get("/health?deep=true")
        probe.assert_called_once_with("https://api.e2b.app/health", timeout=5)
        probe.return_value.__exit__.assert_called_once()
        probe.side_effect = TimeoutError("internal detail")
        timeout = client.get("/health?deep=true")
    assert response.json() == {
        "status": "ok",
        "version": __version__,
        "checks": {"anthropic_api_key": True, "e2b_api_key": True, "e2b_api": True},
    }
    assert timeout.status_code == 200
    assert timeout.json()["status"] == "degraded"
    assert timeout.json()["checks"]["e2b_api"] is False
    assert "internal detail" not in timeout.text


def test_health_and_webhook_requests_follow_the_installed_sdk_endpoint(client, monkeypatch):
    endpoint = "https://sandbox.example.org/api"
    monkeypatch.setenv("E2B_API_URL", endpoint + "/")
    with patch("urllib.request.urlopen") as probe:
        assert client.get("/health?deep=true").json()["checks"]["e2b_api"]
        probe.assert_called_once_with(f"{endpoint}/health", timeout=5)
        probe.return_value.__enter__.return_value.read.return_value = b'{"id":"local"}'
        assert webhook_request("POST", "", "test-key", {"name": "local"}) == {"id": "local"}
        request = probe.call_args.args[0]
        assert request.full_url == f"{endpoint}/events/webhooks"
        assert request.get_header("X-api-key") == "test-key"
        assert json.loads(request.data) == {"name": "local"}
