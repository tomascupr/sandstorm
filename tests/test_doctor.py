"""Tests for the `ds doctor` preflight."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli
from sandstorm.doctor import _probe_e2b, run_checks


def test_e2b_preflight_fetches_a_page_to_validate_credentials():
    from e2b import AuthenticationException

    with patch("e2b.AsyncSandbox.list") as listing:
        page = AsyncMock(side_effect=[AuthenticationException("invalid"), []])
        listing.return_value.next_items = page
        assert asyncio.run(_probe_e2b("invalid")) == (False, "invalid API key (401)")
        assert asyncio.run(_probe_e2b("valid")) == (True, "OK")
        listing.assert_called_with(api_key="valid", limit=1)
        assert page.await_count == 2


def _clear_provider_env(monkeypatch):
    for var in (
        "ANTHROPIC_API_KEY",
        "OPENROUTER_API_KEY",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
        "ANTHROPIC_BASE_URL",
        "E2B_API_KEY",
        "SLACK_BOT_TOKEN",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    ):
        monkeypatch.delenv(var, raising=False)


class TestRunChecks:
    def test_unedited_environment_template_stays_offline(self, tmp_path, monkeypatch):
        template = Path(__file__).resolve().parents[1] / ".env.example"
        (tmp_path / ".env").write_bytes(template.read_bytes())
        monkeypatch.chdir(tmp_path)
        _clear_provider_env(monkeypatch)
        with (
            patch("sandstorm.doctor._probe_anthropic") as model,
            patch("sandstorm.doctor._probe_e2b") as sandbox,
        ):
            result = CliRunner().invoke(cli, ["doctor"])
        model.assert_not_called()
        sandbox.assert_not_called()
        assert result.exit_code == 1
        assert "ANTHROPIC_API_KEY" in result.stdout and "E2B_API_KEY" in result.stdout

    def test_flags_missing_provider_credentials(self, monkeypatch):
        _clear_provider_env(monkeypatch)
        results = asyncio.run(run_checks())
        provider_check = next(c for c in results if c.name == "Provider credentials")
        assert provider_check.passed is False
        assert "ANTHROPIC_API_KEY" in provider_check.hint

        e2b_check = next(c for c in results if c.name == "E2B credentials")
        assert e2b_check.passed is False
        assert "E2B_API_KEY" in e2b_check.hint

    def test_passes_with_custom_base_url_and_valid_e2b(self, monkeypatch):
        _clear_provider_env(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://openrouter.example")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "sk-openrouter-x")
        monkeypatch.setenv("E2B_API_KEY", "e2b_fake_key")

        async def _fake_e2b(api_key):
            return (True, "OK (0 sandboxes visible)")

        with patch("sandstorm.doctor._probe_e2b", side_effect=_fake_e2b):
            results = asyncio.run(run_checks())

        provider_check = next(c for c in results if c.name == "Provider credentials")
        assert provider_check.passed is True
        assert "custom base URL" in provider_check.detail

        e2b_check = next(c for c in results if c.name == "E2B credentials")
        assert e2b_check.passed is True


class TestDoctorCli:
    @pytest.mark.parametrize(
        ("config", "problem"),
        [
            ("{", "JSON syntax"),
            ('{"allowed_tools":false}', "allowed_tools"),
            ('{"channels":{"C1":{"allowed_tools":"Read"}}}', "channel C1"),
        ],
    )
    def test_bad_project_fails_even_with_working_services(self, config, problem, test_env_no_auth):
        Path("sandstorm.json").write_text(config)
        with (
            patch("sandstorm.doctor._probe_anthropic", return_value=(True, "OK")),
            patch("sandstorm.doctor._probe_e2b", return_value=(True, "OK")),
        ):
            result = CliRunner().invoke(cli, ["doctor"])
        assert result.exit_code == 1
        assert "sandstorm.json" in result.output and problem in result.output

    def test_requires_only_active_server_settings(self, monkeypatch, test_env_no_auth):
        monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
        runner = CliRunner()
        assert runner.invoke(cli, ["init", "code-review"]).exit_code == 0
        monkeypatch.chdir("code-review")
        with (
            patch("sandstorm.doctor._probe_anthropic", return_value=(True, "OK")),
            patch("sandstorm.doctor._probe_e2b", return_value=(True, "OK")),
        ):
            missing = runner.invoke(cli, ["doctor"])
            assert missing.exit_code == 1 and "GITHUB_PERSONAL_ACCESS_TOKEN" in missing.output
            monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "local-placeholder")
            valid = runner.invoke(cli, ["doctor"])
            assert valid.exit_code == 0 and "local-placeholder" not in valid.output
            monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN")
            path = Path("sandstorm.json")
            config = json.loads(path.read_text())
            config["allowed_tools"] = ["Read"]
            path.write_text(json.dumps(config))
            disabled = runner.invoke(cli, ["doctor"])
            assert (
                disabled.exit_code == 0 and "GITHUB_PERSONAL_ACCESS_TOKEN" not in disabled.output
            )

    def test_doctor_exits_nonzero_when_checks_fail(self, monkeypatch):
        monkeypatch.setattr("sandstorm.cli.load_dotenv", lambda: None)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_BEDROCK", raising=False)
        monkeypatch.delenv("CLAUDE_CODE_USE_FOUNDRY", raising=False)
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        monkeypatch.delenv("E2B_API_KEY", raising=False)
        monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)

        runner = CliRunner()
        result = runner.invoke(cli, ["doctor"])
        assert result.exit_code == 1
        assert "Provider credentials" in result.output
        assert "E2B_API_KEY" in result.output
