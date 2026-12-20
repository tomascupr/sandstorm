"""An initialized project must work after changing into its directory."""

import os
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from dotenv import dotenv_values

from sandstorm.cli import cli


@pytest.fixture
def parent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        "ANTHROPIC_API_KEY=parent-provider\nE2B_API_KEY=parent-sandbox\n"
    )
    with patch.dict(os.environ, {}, clear=True):
        yield tmp_path


def test_init_and_doctor_agree_on_missing_settings_in_child_directory(parent, monkeypatch):
    runner = CliRunner()
    setup = runner.invoke(cli, ["init", "general-assistant"])
    assert setup.exit_code == 0, setup.output
    assert "ANTHROPIC_API_KEY" in setup.stdout and "E2B_API_KEY" in setup.stdout
    assert "parent-" not in setup.output
    assert "ANTHROPIC_API_KEY" not in os.environ and "E2B_API_KEY" not in os.environ
    monkeypatch.chdir(parent / "general-assistant")
    check = runner.invoke(cli, ["doctor"])
    assert check.exit_code == 1
    assert "ANTHROPIC_API_KEY" in check.stdout and "E2B_API_KEY" in check.stdout


def test_guided_setup_uses_only_new_credentials(parent):
    result = CliRunner().invoke(cli, ["init"], input="\n\nchild-provider\nchild-sandbox\n")
    assert result.exit_code == 0, result.output
    assert "parent-" not in result.output and "child-" not in result.output
    assert dotenv_values(parent / "general-assistant" / ".env") == {
        "ANTHROPIC_API_KEY": "child-provider",
        "E2B_API_KEY": "child-sandbox",
    }


@pytest.mark.parametrize("supplied", [False, True])
def test_review_starter_explains_required_settings_without_copying_keys(parent, supplied):
    key = "GITHUB_PERSONAL_ACCESS_TOKEN"
    if supplied:
        os.environ[key] = "test-github"
    result = CliRunner().invoke(cli, ["init", "pr-review"])
    assert result.exit_code == 0, result.output
    directory = parent / "code-review"
    assert (key in result.output) == (not supplied)
    assert "LINEAR_API_KEY" not in result.output
    assert "test-github" not in result.output and not (directory / ".env").exists()
    assert dotenv_values(directory / ".env.example") == {
        "ANTHROPIC_API_KEY": "",
        "E2B_API_KEY": "",
        key: "",
    }


def test_init_reports_only_missing_destination_settings_without_altering_them(parent):
    destination = parent / "team"
    destination.mkdir()
    existing = destination / ".env"
    existing.write_text("ANTHROPIC_BASE_URL=https://openrouter.ai/api\nE2B_API_KEY=child\n")
    previous = existing.read_bytes()
    result = CliRunner().invoke(cli, ["init", "general-assistant", "team", "--force"])
    assert result.exit_code == 0, result.output
    assert "OPENROUTER_API_KEY" in result.output and "Create .env" not in result.output
    assert "E2B_API_KEY" not in result.output and "ANTHROPIC_API_KEY" not in result.output
    assert existing.read_bytes() == previous
    assert "ANTHROPIC_BASE_URL" not in os.environ and "E2B_API_KEY" not in os.environ


def test_exported_settings_override_destination_without_rewriting_it(parent):
    os.environ.update(
        ANTHROPIC_BASE_URL="https://api.anthropic.com",
        ANTHROPIC_API_KEY="exported-provider",
        E2B_API_KEY="exported-sandbox",
    )
    destination = parent / "team"
    destination.mkdir()
    existing = destination / ".env"
    existing.write_text("ANTHROPIC_BASE_URL=https://openrouter.ai/api\n")
    previous = existing.read_bytes()
    result = CliRunner().invoke(cli, ["init", "general-assistant", "team", "--force"])
    assert result.exit_code == 0, result.output
    assert "API_KEY" not in result.output and "exported-" not in result.output
    assert existing.read_bytes() == previous
