"""Installation and preflight stay aligned with the actual grant and transport."""

import json
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from click.testing import CliRunner
from dotenv import dotenv_values

pytest.importorskip("slack_bolt")
yaml = pytest.importorskip("yaml")

from sandstorm.cli import cli  # noqa: E402
from sandstorm.slack_manifest import load_manifest  # noqa: E402


@pytest.mark.parametrize("http", [True, False])
@pytest.mark.parametrize("brain", [True, False])
@pytest.mark.parametrize("search", [True, False])
def test_print_manifest(http, brain, search):
    args = ["slack", "manifest"]
    endpoint = "https://bot.example.org/slack/events"
    if http:
        args += ["--http-url", endpoint]
    if not brain:
        args.append("--no-brain")
    if not search:
        args.append("--no-search")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    config = yaml.safe_load(result.output)
    features = config["features"]
    scopes = config["oauth_config"]["scopes"]
    settings = config["settings"]
    events = settings["event_subscriptions"]["bot_events"]
    assert features["app_home"]["agent_tasks_enabled"]
    assert features["app_home"]["messages_tab_enabled"]
    assert not features["app_home"]["messages_tab_read_only_enabled"]
    assert "assistant_view" not in features
    assert "suggested_prompts" not in features["agent_view"]
    assert len(features["agent_view"]["agent_description"]) <= 300
    assert 175 <= len(config["display_information"]["long_description"]) <= 4000
    assert {"app_context_changed", "agent_session_stopped", "app_mention", "message.im"} <= set(
        events
    )
    assert not {"message.groups", "message.mpim", "assistant_thread_started"} & set(events)
    assert "channels:join" not in scopes["bot"] and "files:write" in scopes["bot"]
    assert ("channels:read" in scopes["bot"]) == brain
    assert "app_uninstalled" in events
    assert ("message.channels" in events) == brain
    commands = {item["command"] for item in features["slash_commands"]}
    assert ("/brain" in commands) == brain
    assert {"/routine", "/my-apps"} <= commands
    assert ("search:read.public" in scopes["bot"]) == search
    assert scopes.get("bot_optional", []) == (["search:read.public"] if search else [])
    assert not scopes.get("user")
    assert settings["socket_mode_enabled"] is (not http)
    for section in ("interactivity", "event_subscriptions"):
        assert settings[section].get("request_url") == (endpoint if http else None)
    for command in features["slash_commands"]:
        assert command.get("url") == (endpoint if http else None)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://example.org/slack/events",
        "https://bot:password@example.org/slack/events",
        "https://example.org/slack/events?token=hidden",
        "https://example.org/#path",
        "https://bad host/slack/events",
        "https://example.org:fake/slack/events",
    ],
)
def test_invalid_manifest_url(endpoint):
    result = CliRunner().invoke(cli, ["slack", "manifest", "--http-url", endpoint])
    assert result.exit_code == 2 and "--http-url" in result.output


def test_setup_uses_reviewed_manifest_and_never_echoes_credentials(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    browser = MagicMock(return_value=True)
    monkeypatch.setattr("webbrowser.open", browser)
    monkeypatch.setattr("slack_sdk.WebClient.auth_test", lambda self: {"team": "Demo"})
    tokens = ["xoxb-fake-for-test", "xapp-fake-for-test", "z" * 34]
    result = CliRunner().invoke(
        cli, ["slack", "setup", "--no-search"], input="\n".join(tokens + ["n", ""])
    )
    assert result.exit_code == 0, result.exception
    assert all(value not in result.output for value in tokens)
    query = parse_qs(urlsplit(browser.call_args.args[0]).query)
    assert yaml.safe_load(query["manifest_yaml"][0]) == load_manifest(search=False)
    env = dotenv_values(tmp_path / ".env")
    assert env["SANDSTORM_SLACK_SEARCH"] == "0" and env["SANDSTORM_SLACK_BRAIN"] == "1"
    assert env["SLACK_BOT_TOKEN"] == tokens[0]
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600


def test_verification_distinguishes_optional_and_required_scopes(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-fake")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "")
    monkeypatch.setenv("SANDSTORM_BRAIN_DAILY_LIMIT", "0")
    monkeypatch.setenv("SANDSTORM_SLACK_BRAIN", "1")
    monkeypatch.setenv("SANDSTORM_SLACK_SEARCH", "1")
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "Bash,mcp__crm__*")
    response = MagicMock()
    scope = load_manifest()["oauth_config"]["scopes"]["bot"]
    scope.remove("search:read.public")
    response.headers = {"x-oauth-scopes": ",".join(scope)}
    response.read.return_value = json.dumps({"ok": True, "team": "Demo", "bot_id": "B1"}).encode()
    probe = MagicMock()
    probe.return_value.__enter__.return_value = response
    monkeypatch.setattr("urllib.request.urlopen", probe)
    runner = CliRunner()
    result = runner.invoke(cli, ["slack", "verify"])
    assert result.exit_code == 0
    assert "optional scope missing" in result.output
    assert "2 rule(s)" in result.output
    assert "xoxb-fake" not in result.output
    assert runner.invoke(cli, ["slack", "verify", "--http"]).exit_code == 1
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "x" * 32)
    assert runner.invoke(cli, ["slack", "verify", "--http"]).exit_code == 0
    scope.remove("files:write")
    response.headers = {"x-oauth-scopes": ",".join(scope)}
    missing = runner.invoke(cli, ["slack", "verify"])
    assert missing.exit_code == 1 and "missing files:write" in missing.output
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "Bash*")
    bad = runner.invoke(cli, ["slack", "verify"])
    assert bad.exit_code == 1 and "SANDSTORM_SLACK_APPROVAL_TOOLS" in bad.output


@pytest.mark.parametrize(
    ("flags", "missing"),
    [([], "SLACK_BOT_TOKEN"), (["--http"], "SLACK_SIGNING_SECRET")],
)
def test_missing_transport_credentials_are_actionable(monkeypatch, tmp_path, flags, missing):
    monkeypatch.chdir(tmp_path)
    for name in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET"):
        monkeypatch.delenv(name, raising=False)
    result = CliRunner().invoke(cli, ["slack", "start", *flags])
    assert result.exit_code == 1
    assert missing in result.output
