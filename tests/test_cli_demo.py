"""An installed CLI should have a useful first step without private settings."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli
from sandstorm.triggers import load_triggers, render_prompt

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "company-agent"


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("E2B_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("The offline demo tried to read project settings or run an agent")

    monkeypatch.setattr("sandstorm.cli.load_dotenv", unexpected)
    monkeypatch.setattr("sandstorm.config.load_sandstorm_config", unexpected)
    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", unexpected)
    return CliRunner()


def test_demo_ignores_local_configuration_and_does_not_create_state(offline, tmp_path):
    (tmp_path / "sandstorm.json").write_text("private invalid configuration")
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=private")
    result = offline.invoke(cli, ["demo"])
    assert result.exit_code == 0, result.output
    assert "private" not in result.output
    assert "Fictional Slack conversation" in result.output
    assert "North depot" in result.output and "lockers" in result.output
    assert "company brain" in result.output and ":clipboard:" in result.output
    assert "Skill, Read, Write" in result.output and "ds demo --prompt" in result.output
    assert set(p.name for p in tmp_path.iterdir()) == {".env", "sandstorm.json"}


def test_demo_prompt_matches_the_shipped_slack_example(offline):
    config = json.loads((EXAMPLE / "sandstorm.json").read_text())
    fixture = json.loads((EXAMPLE / "decision.json").read_text())
    (trigger,) = load_triggers(config)
    result = offline.invoke(cli, ["demo", "--prompt"])
    assert result.exit_code == 0, result.output
    assert result.stdout == render_prompt(trigger.prompt, **fixture) + "\n"


def test_demo_reports_missing_example(offline, monkeypatch, tmp_path):
    monkeypatch.setattr("sandstorm.cli_demo._example_directory", lambda: tmp_path)
    result = offline.invoke(cli, ["demo"])
    assert result.exit_code == 1
    assert "Reinstall Sandstorm" in result.stderr


def test_first_run_help_shows_offline_and_live_paths(offline):
    result = offline.invoke(cli, ["--help"])
    assert result.exit_code == 0
    for text in (
        "ds demo",
        "No keys required",
        "ds init",
        "ds doctor",
        'ds "Draft a launch plan"',
        "ds slack setup",
        "ds slack verify",
        "ds slack start",
        "can incur charges",
    ):
        assert text in result.stdout
    assert offline.invoke(cli, []).output == result.output
