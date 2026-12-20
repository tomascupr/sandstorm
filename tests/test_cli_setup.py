"""Exercise first-run paths with synthetic credentials and local test doubles."""

import shlex
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from dotenv import dotenv_values

from sandstorm.cli import cli
from sandstorm.cli_project import upsert_env_file


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "sandstorm.cli._resolve_init_env_values",
        lambda: ({}, ["E2B_API_KEY", "ANTHROPIC_API_KEY"]),
    )
    return CliRunner()


def test_init_can_stop_after_one_hidden_input_without_saving_partial_credentials(runner, tmp_path):
    result = runner.invoke(cli, ["init"], input="\n\nprivate-provider\n\n")
    assert result.exit_code == 0, result.output
    assert "private-provider" not in result.output
    assert "ds doctor" in result.output
    assert "Create .env" in result.output and "ANTHROPIC_API_KEY" in result.output
    assert not (tmp_path / "general-assistant" / ".env").exists()


def test_named_project_next_steps_are_shell_safe_and_check_status_before_running(runner):
    directory = "Team's project $HOME"
    result = runner.invoke(cli, ["init", "general-assistant", directory])
    assert result.exit_code == 0, result.output
    change_dir = next(s.strip() for s in result.output.splitlines() if s.strip().startswith("cd "))
    assert shlex.split(change_dir) == ["cd", directory]
    assert shlex.quote(directory) in result.output
    assert result.output.index("ds doctor") < result.output.index('ds "')


def test_env_update_preserves_unrelated_duplicates_comments_and_mixed_quotes(tmp_path):
    env = tmp_path / ".env"
    original = (
        "# Existing project settings\n"
        "export OTHER='keep spaces'\n"
        'DUPLICATE="first"\n'
        "DUPLICATE='second # still part of the value'\n"
        "UNQUOTED=original\n"
    )
    env.write_text(original + 'CHANGE="old"\nCHANGE=older\n')
    new_value = "we're keeping \\ backslashes"
    assert upsert_env_file(env, "CHANGE", new_value)
    updated = env.read_text()
    assert updated.startswith(original)
    assert updated.count("CHANGE=") == 2 and "old" not in updated
    assert dotenv_values(env)["CHANGE"] == new_value
    assert not upsert_env_file(env, "CHANGE", new_value)
    assert env.read_text() == updated


def test_deferred_init_preserves_parent_env_and_writes_no_credentials(runner, tmp_path):
    env = tmp_path / ".env"
    env.write_text('TEAM="Product"\nDUPLICATE=old\nDUPLICATE=latest\n')
    previous = env.read_bytes()
    result = runner.invoke(cli, ["init"], input="\n\n\n")
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "general-assistant" / ".env").exists()
    assert env.read_bytes() == previous


@pytest.mark.parametrize("http", [True, False])
def test_slack_start_routes_to_selected_transport(runner, monkeypatch, http):
    fake = SimpleNamespace(run_socket_mode=Mock(), run_http_mode=Mock())
    monkeypatch.setitem(sys.modules, "sandstorm.slack", fake)
    options = ["--http", "--host", "127.0.0.1", "--port", "9090"] if http else []
    result = runner.invoke(cli, ["slack", "start", *options])
    assert result.exit_code == 0, result.output
    if http:
        fake.run_http_mode.assert_called_once_with(host="127.0.0.1", port=9090)
        fake.run_socket_mode.assert_not_called()
    else:
        fake.run_socket_mode.assert_called_once_with()
        fake.run_http_mode.assert_not_called()


def test_slack_install_hint_covers_both_wheel_and_checkout(runner, monkeypatch):
    monkeypatch.setitem(sys.modules, "sandstorm.slack", None)
    result = runner.invoke(cli, ["slack", "start"])
    assert result.exit_code == 1
    assert "uv sync --locked --extra slack" in result.stderr
    assert "duvo-sandstorm[slack]" in result.stderr


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.parametrize("generated", [True, False])
def test_webhook_secret_is_shown_only_for_unsaved_generated_values(
    runner, tmp_path, monkeypatch, generated, save
):
    secret = "private-signature"
    monkeypatch.setenv("SANDSTORM_WEBHOOK_SECRET", "" if generated else secret)
    monkeypatch.setenv("E2B_API_KEY", "test-sandbox")
    monkeypatch.setattr("sandstorm.cli_webhook.secrets.token_hex", lambda size: secret)
    monkeypatch.setattr(
        "sandstorm.e2b_api.webhook_request",
        lambda method, path, key, payload, **kwargs: {"id": "test", **payload},
    )
    env = tmp_path / ".env"
    env.write_text("OTHER_SETTING=keep\n", encoding="utf-8")
    env.chmod(0o644)
    options = [] if save else ["--no-save"]
    result = runner.invoke(cli, ["webhook", "register", "https://example.org", *options])
    assert result.exit_code == 0, result.output
    assert "test-sandbox" not in result.output
    assert secret not in result.stdout
    assert result.stderr.count(secret) == int(generated and not save)
    assert dotenv_values(env)["OTHER_SETTING"] == "keep"
    if save:
        assert dotenv_values(env)["SANDSTORM_WEBHOOK_SECRET"] == secret
        assert env.stat().st_mode & 0o777 == 0o600
    else:
        assert "SANDSTORM_WEBHOOK_SECRET" not in dotenv_values(env)
