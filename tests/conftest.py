import os
from collections import OrderedDict
from contextlib import chdir
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def pytest_configure(config):
    """Keep local settings and data out of imports, including --collect-only."""
    env = pytest.MonkeyPatch()
    config.add_cleanup(env.undo)
    prefixes = (
        "ANTHROPIC_",
        "AWS_",
        "AZURE_",
        "CLAUDE_CODE_USE_",
        "E2B_",
        "GOOGLE_",
        "LINEAR_",
        "OPENROUTER_",
        "OTEL_",
        "SANDSTORM_",
        "SLACK_",
    )
    for key in tuple(os.environ):
        if key.startswith(prefixes) or key == "CORS_ORIGINS":
            env.delenv(key)

    # Importing the app reads .env and can compact or migrate the two stores.
    # A fixture would run too late for test modules that import it at collection.
    with TemporaryDirectory() as project, chdir(project):
        import sandstorm.main  # noqa: F401


@pytest.fixture(autouse=True)
def isolated_project(tmp_path, monkeypatch):
    """Application modules hold aliases to these stores. Reset their contents in place."""
    from sandstorm import config
    from sandstorm.memory import memory_store
    from sandstorm.store import run_store

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run_store, "_index", OrderedDict())
    monkeypatch.setattr(run_store, "_older_active", {})
    monkeypatch.setattr(memory_store, "_memories", OrderedDict())
    monkeypatch.setattr(config, "_config_cache", None)
    monkeypatch.setattr(config, "_env_mtime", 0.0)
    monkeypatch.setattr(config, "_LOADED_DOTENV_VALUES", {})
    with patch.dict(os.environ):
        yield


@pytest.fixture
def valid_token():
    """Generate a valid test token (32+ characters)."""
    return "test-token-12345678901234567890abcdef"


@pytest.fixture
def previous_token():
    """Generate a previous token for rotation testing."""
    return "prev-token-12345678901234567890abcdef"


@pytest.fixture
def test_env(monkeypatch, valid_token):
    """Setup test environment with auth enabled."""
    monkeypatch.setenv("SANDSTORM_API_KEY", valid_token)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key-123")
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_123")
    monkeypatch.setenv("CORS_ORIGINS", "*")
    return valid_token


@pytest.fixture
def test_env_no_auth(monkeypatch):
    """Setup test environment without auth (local dev mode)."""
    monkeypatch.delenv("SANDSTORM_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key-123")
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_123")
    monkeypatch.setenv("CORS_ORIGINS", "*")


@pytest.fixture
def test_env_with_rotation(monkeypatch, valid_token, previous_token):
    """Setup test environment with token rotation support."""
    monkeypatch.setenv("SANDSTORM_API_KEY", valid_token)
    monkeypatch.setenv("SANDSTORM_API_KEY_PREVIOUS", previous_token)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-key-123")
    monkeypatch.setenv("E2B_API_KEY", "e2b_test_key_123")
    monkeypatch.setenv("CORS_ORIGINS", "*")
    return valid_token, previous_token


@pytest.fixture
def mock_sandbox():
    """Mock sandbox execution to prevent actual E2B calls."""

    async def _mock_generator(*args, **kwargs):
        yield '{"type": "status", "status": "running"}'
        yield '{"type": "output", "output": "test output"}'
        yield '{"type": "result", "subtype": "success"}'

    with patch(
        "sandstorm.main.run_agent_in_sandbox",
        side_effect=_mock_generator,
    ) as mock:
        yield mock


@pytest.fixture
def client(test_env, mock_sandbox):
    """TestClient with auth enabled."""
    from sandstorm.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def client_no_auth(test_env_no_auth, mock_sandbox):
    """TestClient without auth (local dev mode)."""
    from sandstorm.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def client_with_rotation(test_env_with_rotation, mock_sandbox):
    """TestClient with token rotation enabled."""
    from sandstorm.main import app

    with TestClient(app) as test_client:
        yield test_client
