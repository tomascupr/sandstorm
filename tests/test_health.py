from unittest.mock import patch

from sandstorm import __version__


def test_shallow_health_never_probes_e2b(client):
    with patch("urllib.request.urlopen") as probe:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}
    probe.assert_not_called()


def test_deep_health_closes_response_and_reports_errors(client):
    with patch("urllib.request.urlopen") as probe:
        response = client.get("/health?deep=true")
        probe.assert_called_once_with("https://api.e2b.dev/health", timeout=5)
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
