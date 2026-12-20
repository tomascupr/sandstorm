"""Provider selection across setup, preflight and sandbox execution. No network."""

import asyncio
import os
from unittest.mock import Mock, patch

import pytest

from sandstorm import doctor
from sandstorm.cli import _resolve_init_env_values
from sandstorm.models import QueryRequest
from sandstorm.sandbox import _read_gcp_credentials, _runner_env

ROUTER = "https://openrouter.ai/api"


@pytest.fixture(autouse=True)
def isolated_env():
    with patch.dict(os.environ, {"E2B_API_KEY": "sandbox"}, clear=True):
        yield


def _run(**overrides):
    return _runner_env(QueryRequest(prompt="hello", **overrides))


def test_integration_keys_are_only_resolved_inside_explicit_server_settings():
    os.environ.update(ANTHROPIC_API_KEY="direct", LINEAR_API_KEY="integration")
    assert _run() == {"ANTHROPIC_API_KEY": "direct"}


@pytest.mark.parametrize("base", ["", ROUTER, f"{ROUTER}/", f"{ROUTER}/v1"])
def test_openrouter_key_and_alias_are_sufficient(base):
    os.environ.update(
        OPENROUTER_API_KEY="router",
        ANTHROPIC_BASE_URL=base,
        ANTHROPIC_DEFAULT_SONNET_MODEL="vendor/model",
    )
    expected = {
        "ANTHROPIC_BASE_URL": ROUTER,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "router",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "vendor/model",
    }
    assert _run() == expected
    settings, missing = _resolve_init_env_values()
    assert not missing and settings["ANTHROPIC_BASE_URL"] == ROUTER
    assert settings["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "vendor/model"
    assert settings["OPENROUTER_API_KEY"] == "router"


def test_request_overrides_and_fixed_endpoints():
    os.environ.update(ANTHROPIC_API_KEY="direct", OPENROUTER_API_KEY="router")
    assert _run() == {"ANTHROPIC_API_KEY": "direct"}
    assert _run(anthropic_api_key="a", openrouter_api_key="b") == {"ANTHROPIC_API_KEY": "a"}
    routed = {"ANTHROPIC_BASE_URL": ROUTER, "ANTHROPIC_API_KEY": "", "ANTHROPIC_AUTH_TOKEN": "b"}
    assert _run(openrouter_api_key="b") == routed
    os.environ["ANTHROPIC_BASE_URL"] = ROUTER
    assert _run(anthropic_api_key="a") == {**routed, "ANTHROPIC_AUTH_TOKEN": "router"}
    del os.environ["OPENROUTER_API_KEY"]
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        _run()
    os.environ["ANTHROPIC_AUTH_TOKEN"] = "b"
    assert _run() == routed
    os.environ["ANTHROPIC_BASE_URL"] = "https://api.anthropic.com"
    assert _run(openrouter_api_key="b") == {"ANTHROPIC_API_KEY": "direct"}


def test_gateway_never_inherits_a_different_providers_key():
    gateway = "https://openrouter.ai.example.org/api"
    os.environ.update(
        ANTHROPIC_BASE_URL=gateway,
        ANTHROPIC_API_KEY="direct",
        OPENROUTER_API_KEY="router",
        AWS_SECRET_ACCESS_KEY="aws",
    )
    with pytest.raises(ValueError, match="ANTHROPIC_AUTH_TOKEN"):
        _run()
    os.environ["ANTHROPIC_AUTH_TOKEN"] = "proxy"
    request = QueryRequest(prompt="hello", anthropic_api_key="a", openrouter_api_key="b")
    os.environ.update(ANTHROPIC_BASE_URL=ROUTER, ANTHROPIC_AUTH_TOKEN="other-turn")
    assert _runner_env(request) == {
        "ANTHROPIC_BASE_URL": gateway,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_AUTH_TOKEN": "proxy",
    }
    assert "proxy" not in request.model_dump_json()


def test_foundry_migrates_legacy_names_and_prefers_current_settings():
    os.environ.update(
        CLAUDE_CODE_USE_FOUNDRY="true",
        AZURE_FOUNDRY_RESOURCE="legacy",
        AZURE_API_KEY="old",
        ANTHROPIC_API_KEY="direct",
        ANTHROPIC_BASE_URL=ROUTER,
        OPENROUTER_API_KEY="router",
        AWS_SECRET_ACCESS_KEY="aws",
    )
    expected = {
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "ANTHROPIC_FOUNDRY_RESOURCE": "legacy",
        "ANTHROPIC_FOUNDRY_API_KEY": "old",
    }
    assert _run() == expected
    assert _resolve_init_env_values() == ({"E2B_API_KEY": "sandbox", **expected}, [])
    os.environ.update(ANTHROPIC_FOUNDRY_RESOURCE="current", ANTHROPIC_FOUNDRY_API_KEY="new")
    assert _run() == {
        **expected,
        "ANTHROPIC_FOUNDRY_RESOURCE": "current",
        "ANTHROPIC_FOUNDRY_API_KEY": "new",
    }
    endpoint = "https://resource.services.ai.azure.com/anthropic"
    os.environ.update(ANTHROPIC_FOUNDRY_BASE_URL=endpoint, ANTHROPIC_FOUNDRY_AUTH_TOKEN="entra")
    assert _run() == {
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "ANTHROPIC_FOUNDRY_BASE_URL": endpoint,
        "ANTHROPIC_FOUNDRY_AUTH_TOKEN": "entra",
    }


def test_bedrock_forwards_one_auth_method_and_ignores_disabled_vertex():
    os.environ.update(
        CLAUDE_CODE_USE_BEDROCK="1",
        CLAUDE_CODE_USE_VERTEX="0",
        GOOGLE_APPLICATION_CREDENTIALS="/missing/vertex.json",
        ANTHROPIC_API_KEY="direct",
        ANTHROPIC_AUTH_TOKEN="gateway",
        AWS_REGION="us-east-1",
        AWS_ACCESS_KEY_ID="access",
        AWS_SECRET_ACCESS_KEY="secret",
        AWS_SESSION_TOKEN="session",
    )
    request = QueryRequest(prompt="hello")
    assert _read_gcp_credentials(request) is None
    base = {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "us-east-1"}
    assert _runner_env(request) == {
        **base,
        "AWS_ACCESS_KEY_ID": "access",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "AWS_SESSION_TOKEN": "session",
    }
    os.environ["AWS_BEARER_TOKEN_BEDROCK"] = "bearer"
    assert _run() == {**base, "AWS_BEARER_TOKEN_BEDROCK": "bearer"}


def test_vertex_file_and_provider_are_bound_to_the_same_request(tmp_path):
    path = tmp_path / "vertex.json"
    path.write_text("test credential")
    os.environ.update(
        CLAUDE_CODE_USE_VERTEX="1",
        CLOUD_ML_REGION="global",
        ANTHROPIC_VERTEX_PROJECT_ID="project",
        GOOGLE_APPLICATION_CREDENTIALS=str(path),
        ANTHROPIC_API_KEY="direct",
    )
    request = QueryRequest(prompt="hello")
    os.environ.update(CLAUDE_CODE_USE_VERTEX="false", GOOGLE_APPLICATION_CREDENTIALS="other")
    assert _read_gcp_credentials(request) == "test credential"
    assert _runner_env(request) == {
        "CLAUDE_CODE_USE_VERTEX": "1",
        "CLOUD_ML_REGION": "global",
        "ANTHROPIC_VERTEX_PROJECT_ID": "project",
    }
    assert _run() == {"ANTHROPIC_API_KEY": "direct"}


def test_doctor_only_probes_direct_anthropic(monkeypatch):
    del os.environ["E2B_API_KEY"]
    probe = Mock(return_value=(True, "valid"))
    monkeypatch.setattr(doctor, "_probe_anthropic", probe)
    os.environ.update(ANTHROPIC_API_KEY="direct", OPENROUTER_API_KEY="router")
    assert asyncio.run(doctor.run_checks())[0].passed
    probe.assert_called_once_with("direct")
    os.environ["ANTHROPIC_BASE_URL"] = ROUTER
    assert "openrouter" in asyncio.run(doctor.run_checks())[0].detail
    os.environ["CLAUDE_CODE_USE_FOUNDRY"] = "1"
    incomplete = asyncio.run(doctor.run_checks())[0]
    assert not incomplete.passed and "ANTHROPIC_FOUNDRY_RESOURCE" in incomplete.hint
    os.environ["CLAUDE_CODE_USE_VERTEX"] = "1"
    with pytest.raises(ValueError, match="only one cloud"):
        _run()
    assert not asyncio.run(doctor.run_checks())[0].passed
    probe.assert_called_once()
