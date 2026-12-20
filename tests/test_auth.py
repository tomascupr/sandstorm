from unittest.mock import AsyncMock, patch

import pytest


class TestStartupValidation:
    """Test that API key validation works correctly at startup."""

    def test_startup_fails_if_key_too_short(self, monkeypatch):
        """Startup must fail if SANDSTORM_API_KEY is shorter than 32 characters."""
        monkeypatch.setenv("SANDSTORM_API_KEY", "short-key")

        from sandstorm.auth import load_api_keys

        with pytest.raises(ValueError, match="must be at least 32 characters long"):
            load_api_keys()

    def test_startup_succeeds_with_valid_key(self, monkeypatch):
        """Startup succeeds with valid 32+ character key."""
        valid_key = "test-token-12345678901234567890abcdef"
        monkeypatch.setenv("SANDSTORM_API_KEY", valid_key)

        from sandstorm.auth import is_auth_enabled, load_api_keys

        load_api_keys()
        assert is_auth_enabled()

    def test_startup_without_key_disables_auth(self, monkeypatch):
        """When SANDSTORM_API_KEY is not set, auth is disabled."""
        monkeypatch.delenv("SANDSTORM_API_KEY", raising=False)

        from sandstorm.auth import is_auth_enabled, load_api_keys

        load_api_keys()
        assert not is_auth_enabled()


class TestAuthentication:
    """Test authentication success and failure scenarios."""

    def test_valid_token_succeeds(self, client, valid_token, mock_sandbox):
        """Valid Bearer token allows request to proceed."""
        response = client.post(
            "/query",
            headers={"Authorization": f"Bearer {valid_token}"},
            json={"prompt": "test prompt"},
        )

        assert response.status_code == 200
        assert response.headers["content-type"] == "text/event-stream; charset=utf-8"

    def test_missing_token_returns_401_with_www_authenticate(self, client, mock_sandbox):
        """Request without Authorization header returns 401 with WWW-Authenticate header."""
        response = client.post(
            "/query",
            json={"prompt": "test prompt"},
        )

        assert response.status_code == 401
        assert "WWW-Authenticate" in response.headers
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert response.json()["detail"] == "Not authenticated"

    def test_invalid_token_returns_401(self, client, mock_sandbox):
        """Request with invalid token returns 401."""
        response = client.post(
            "/query",
            headers={"Authorization": "Bearer invalid-token-xyz"},
            json={"prompt": "test prompt"},
        )

        assert response.status_code == 401
        assert response.json()["detail"] == "Invalid authentication credentials"

    def test_token_rotation_with_previous_key(
        self, client_with_rotation, test_env_with_rotation, mock_sandbox
    ):
        """Both current and previous tokens are accepted during rotation."""
        current_token, previous_token = test_env_with_rotation

        response_current = client_with_rotation.post(
            "/query",
            headers={"Authorization": f"Bearer {current_token}"},
            json={"prompt": "test with current"},
        )
        assert response_current.status_code == 200

        response_previous = client_with_rotation.post(
            "/query",
            headers={"Authorization": f"Bearer {previous_token}"},
            json={"prompt": "test with previous"},
        )
        assert response_previous.status_code == 200

    def test_malformed_auth_header(self, client, mock_sandbox):
        """Malformed Authorization header (not Bearer scheme) returns 401."""
        response = client.post(
            "/query",
            headers={"Authorization": "token-without-bearer-prefix"},
            json={"prompt": "test"},
        )
        assert response.status_code == 401

        response = client.post(
            "/query",
            headers={"Authorization": "Basic dGVzdDp0ZXN0"},
            json={"prompt": "test"},
        )
        assert response.status_code == 401


class TestOptionalAuth:
    """Auth is optional -- disabled when SANDSTORM_API_KEY is not set."""

    def test_no_auth_required_when_key_not_set(self, client_no_auth, mock_sandbox):
        """Without SANDSTORM_API_KEY, requests proceed without auth."""
        response = client_no_auth.post(
            "/query",
            json={"prompt": "test prompt"},
        )
        assert response.status_code == 200

    def test_health_works_without_auth(self, client_no_auth):
        """Health endpoint works without auth configured."""
        response = client_no_auth.get("/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    def test_runs_work_without_auth(self, client_no_auth):
        """Run history remains accessible when auth is disabled."""
        response = client_no_auth.get("/runs")
        assert response.status_code == 200
        assert isinstance(response.json(), list)


class TestSecurityGuarantees:
    """Critical security tests - unauthorized requests must never execute code."""

    def test_unauthorized_never_executes_sandbox(self, client):
        """Unauthorized requests must never reach sandbox execution."""
        with patch("sandstorm.main.run_agent_in_sandbox") as mock_sandbox:
            mock_sandbox.return_value = AsyncMock()

            response = client.post("/query", json={"prompt": "test"})
            assert response.status_code == 401
            mock_sandbox.assert_not_called()

            response = client.post(
                "/query",
                headers={"Authorization": "Bearer invalid-token"},
                json={"prompt": "test"},
            )
            assert response.status_code == 401
            mock_sandbox.assert_not_called()


class TestRequestValidation:
    def test_missing_setting_does_not_echo_prompt_or_keys(
        self, client, valid_token, monkeypatch, caplog, mock_sandbox
    ):
        monkeypatch.delenv("E2B_API_KEY")
        response = client.post(
            "/query",
            headers={"Authorization": f"Bearer {valid_token}"},
            json={"prompt": "private request", "anthropic_api_key": "caller-model-key"},
        )
        assert response.status_code == 422
        [error] = response.json()["detail"]
        assert error["loc"] == ["body"] and "E2B_API_KEY" in error["msg"]
        assert set(error) == {"type", "loc", "msg"}
        for value in ("private request", "caller-model-key", valid_token):
            assert value not in response.text + caplog.text
        mock_sandbox.assert_not_called()

    @pytest.mark.parametrize(
        ("body", "loc", "hint"),
        [
            ({"promt": "private typo"}, ["body", "prompt"], "required"),
            ({"timeout": 1}, ["body", "timeout"], "5"),
            ({"allowed_tools": [3]}, ["body", "allowed_tools", 0], "string"),
            ({"files": {"private name": 3}}, ["body", "files"], "string"),
            ({"files": {"/private": "private data"}}, ["body", "files"], "relative paths"),
            ({"extra_agents": {"private name": {}}}, ["body", "extra_agents"], "letters"),
            (
                {"extra_skills": {"private name": "private data"}},
                ["body", "extra_skills"],
                "letters",
            ),
        ],
    )
    def test_corrective_detail_omits_submitted_values_and_dictionary_keys(
        self, client_no_auth, mock_sandbox, body, loc, hint
    ):
        if "promt" not in body:
            body = {"prompt": "private request", **body}
        response = client_no_auth.post("/query", json=body)
        assert response.status_code == 422
        [error] = response.json()["detail"]
        assert set(error) == {"type", "loc", "msg"}
        assert error["loc"] == loc and hint in error["msg"]
        assert "private" not in response.text
        mock_sandbox.assert_not_called()

    def test_helpful_url_parameter_errors_are_preserved(self, client_no_auth):
        response = client_no_auth.get("/runs?view=invalid")
        assert response.status_code == 422
        [error] = response.json()["detail"]
        assert error["loc"] == ["query", "view"]
        assert "summary" in error["msg"] and "full" in error["msg"]
        assert set(error) == {"type", "loc", "msg"}

    def test_invalid_json_keeps_offset_without_the_body(self, client_no_auth):
        response = client_no_auth.post(
            "/query",
            content=b'{"prompt": "private request",',
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 422
        [error] = response.json()["detail"]
        assert error["type"] == "json_invalid" and isinstance(error["loc"][1], int)
        assert "private" not in response.text

    def test_openapi_documents_actual_query_stream_and_validation_errors(self, client_no_auth):
        spec = client_no_auth.get("/openapi.json").json()

        def schema(reference):
            return spec["components"]["schemas"][reference["$ref"].split("/")[-1]]

        query = spec["paths"]["/query"]["post"]["responses"]
        assert set(query["200"]["content"]) == {"text/event-stream"}
        for path, method in (("/query", "post"), ("/runs", "get"), ("/health", "get")):
            response = spec["paths"][path][method]["responses"]["422"]
            problem = schema(response["content"]["application/json"]["schema"])
            issue = schema(problem["properties"]["detail"]["items"])
            assert set(issue["properties"]) == set(issue["required"]) == {"loc", "msg", "type"}


class TestHealthEndpoint:
    """Health endpoint should not require authentication."""

    def test_health_endpoint_no_auth_required(self, client):
        """Health endpoint must be accessible without authentication."""
        response = client.get("/health")

        assert response.status_code == 200
        assert response.json()["status"] == "ok"


class TestRunsEndpointAuth:
    """Run history should follow the same auth rules as /query."""

    @pytest.mark.parametrize("path", ["/runs", "/runs?view=summary&limit=200"])
    def test_runs_require_auth_when_enabled(self, client, path):
        response = client.get(path)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"

    def test_runs_accept_valid_token(self, client, valid_token):
        response = client.get("/runs", headers={"Authorization": f"Bearer {valid_token}"})
        assert response.status_code == 200
        assert isinstance(response.json(), list)

    def test_dashboard_remains_public_with_auth_enabled(self, client, valid_token):
        response = client.get("/")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "default-src 'self'" in response.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"
        assert valid_token not in response.text
        for path in (
            "/static/dashboard.css",
            "/static/dashboard.js",
            "/assets/sandstorm-icon.png",
        ):
            assert path in response.text
            asset = client.get(path)
            assert asset.status_code == 200
            assert valid_token.encode() not in asset.content


def test_unavailable_memory_stops_execution_without_disclosing_the_request(
    client, valid_token, mock_sandbox, caplog
):
    with patch("sandstorm.main.memory_store.remember", side_effect=OSError("internal path")):
        response = client.post(
            "/query",
            headers={"Authorization": f"Bearer {valid_token}"},
            json={"prompt": "go", "remember": "private text"},
        )
    assert response.status_code == 503
    assert "did not start" in response.json()["error"]
    for text in ("internal path", "private text"):
        assert text not in response.text + caplog.text
    mock_sandbox.assert_not_called()


class TestEdgeCases:
    """Test edge cases and unusual input scenarios."""

    def test_empty_bearer_token(self, client):
        """Empty Bearer token returns 401."""
        response = client.post(
            "/query",
            headers={"Authorization": "Bearer "},
            json={"prompt": "test"},
        )
        assert response.status_code == 401

    def test_case_sensitive_token_validation(self, client, valid_token):
        """Token comparison must be case-sensitive."""
        uppercase_token = valid_token.upper()

        response = client.post(
            "/query",
            headers={"Authorization": f"Bearer {uppercase_token}"},
            json={"prompt": "test"},
        )
        assert response.status_code == 401

    def test_previous_key_too_short_is_ignored(self, monkeypatch, valid_token):
        """SANDSTORM_API_KEY_PREVIOUS shorter than 32 chars is silently ignored."""
        monkeypatch.setenv("SANDSTORM_API_KEY", valid_token)
        monkeypatch.setenv("SANDSTORM_API_KEY_PREVIOUS", "short")

        from sandstorm.auth import load_api_keys

        load_api_keys()
        from sandstorm import auth

        assert len(auth._valid_keys) == 1


class TestLogging:
    """Test security logging behavior."""

    def test_failed_auth_logs_ip_address(self, client, caplog):
        """Failed authentication attempts should log IP address."""
        import logging

        caplog.set_level(logging.WARNING)

        response = client.post(
            "/query",
            headers={"Authorization": "Bearer invalid-token"},
            json={"prompt": "test"},
        )

        assert response.status_code == 401
        log_messages = [record.message for record in caplog.records]
        assert any("testclient" in msg for msg in log_messages)

    def test_failed_auth_redacts_full_token(self, client, caplog):
        """Failed authentication should not log full token."""
        import logging

        caplog.set_level(logging.WARNING)

        full_token = "secret-token-12345678901234567890"

        response = client.post(
            "/query",
            headers={"Authorization": f"Bearer {full_token}"},
            json={"prompt": "test"},
        )

        assert response.status_code == 401
        log_text = " ".join([record.message for record in caplog.records])
        assert full_token not in log_text
        assert full_token[:8] not in log_text
