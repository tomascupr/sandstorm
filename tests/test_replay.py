import json

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli
from sandstorm.config import _build_agent_config
from sandstorm.store import RunStore


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "current-model-key")
    monkeypatch.setenv("E2B_API_KEY", "current-runtime-key")
    store = RunStore(tmp_path / "runs.jsonl")
    monkeypatch.setattr("sandstorm.store.run_store", store)
    return store


@pytest.fixture
def requests(monkeypatch):
    captured = []

    async def run(request, request_id):
        captured.append(request)
        yield '{"type":"system","subtype":"init","model":"actual-model"}'
        yield '{"type":"result","subtype":"success","cost_usd":1.0,"total_cost_usd":0}'
        yield '{"type":"file","name":"report.txt"}'

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
    return captured


def test_fresh_replay_restores_only_supported_values(history, requests, tmp_path):
    history.create(
        id="http",
        model="original",
        prompt="review this",
        files_count=1,
        config_snapshot={
            "timeout": 61,
            "max_turns": 2,
            "allowed_tools": ["Bash"],
            "files": {"doc.txt": "saved"},
            "anthropic_api_key": "ignored",
            "e2b_api_key": "ignored",
            "mcp_servers": {"example": {"command": "ignored"}},
        },
    )
    history.complete("http", cost_usd=0.1, agent_session_id="old", sandbox_id="sbx")
    before = history.list()
    (tmp_path / "doc.txt").write_text("different local version")
    result = CliRunner().invoke(cli, ["replay", "http", "--json-output", "-o", "report.md"])
    assert result.exit_code == 0, result.output
    assert [json.loads(line)["type"] for line in result.stdout.splitlines()] == [
        "system",
        "result",
        "file",
    ]
    assert history.list() == before
    assert len(requests) == 1
    request = requests[0]
    assert request.model == "original" and request.timeout == 61 and request.max_turns == 2
    assert request.files == {"doc.txt": "saved"}
    assert request.anthropic_api_key == "current-model-key"
    assert request.e2b_api_key == "current-runtime-key"
    assert request.allowed_tools == request.allowed_mcp_servers == []
    assert request.resume is None and request.fork_session is None
    report = (tmp_path / "report.md").read_text()
    assert "actual-model" in report and "0.0000" in report
    assert "| Turns | n/a | n/a | n/a |" in report
    assert "fresh sandbox" in report
    assert "Replay report" not in result.stderr


def test_slack_prompt_only_without_approval_or_memory(history, requests):
    history.create(
        id="slack",
        prompt="Write a summary",
        team_id="T1",
        user_id="U1",
        channel_id="C1",
        thread_ts="172.0",
        files_count=2,
        model="sonnet",
        config_snapshot={"allowed_tools": ["Bash", "mcp__tasks__update"]},
    )
    history.complete("slack", agent_session_id="private", sandbox_id="sbx")
    result = CliRunner().invoke(cli, ["replay", "slack"])
    assert result.exit_code == 0 and "Slack prompt only" in result.stderr
    assert len(requests) == 1
    request = requests[0]
    assert request.prompt == "Write a summary"
    assert request.user_id is request.team_id is request.channel_id is None
    assert request.files is request.resume is request.fork_session is None
    assert request.allowed_mcp_servers == request.allowed_skills == request.allowed_agents == []
    assert request._memory_scopes == frozenset()
    # Check the final runner config even when the local project has integrations.
    config, skills = _build_agent_config(
        request,
        {
            "allowed_tools": ["Bash"],
            "agents": {"editor": {}},
            "mcp_servers": {"tasks": {"token": "ignored"}},
        },
        {"local": {"SKILL.md": "ignored"}},
    )
    assert config["allowed_tools"] == []
    assert config["agents"] == config["mcp_servers"] == skills == {}
    refused = CliRunner().invoke(cli, ["replay", "slack", "--allowed-tools", "Bash"])
    assert refused.exit_code == 1 and "prompt-only" in refused.stderr
    assert len(requests) == 1


@pytest.mark.parametrize(
    "prompt,snapshot",
    [
        ("Thread context:\nprivate\n\nUser request: give an update", {}),
        ("review report", {"files": {"report": "private"}}),
    ],
)
def test_rejects_legacy_slack_context(history, requests, prompt, snapshot):
    history.create("legacy", prompt, None, thread_ts="1.2", config_snapshot=snapshot)
    history.complete("legacy")
    result = CliRunner().invoke(cli, ["replay", "legacy"])
    assert result.exit_code == 1 and "legacy Slack" in result.stderr
    assert "private" not in result.output and not requests


def test_missing_original_prompt_and_active_runs_are_not_replayed(history, requests):
    history.create("old", "preview only", None, raw_prompt="")
    history.complete("old")
    history.create("active", "still running", None)
    for run_id in ("old", "active"):
        assert CliRunner().invoke(cli, ["replay", run_id]).exit_code == 1
    assert not requests


def test_tool_opt_in_respects_both_explicit_lists(history, requests, tmp_path):
    history.create("r", "read", None, config_snapshot={"allowed_tools": ["Read", "Write"]})
    history.complete("r")
    (tmp_path / "sandstorm.json").write_text('{"allowed_tools":["Read","Bash"]}')
    for tool in ("Write", "Bash"):
        result = CliRunner().invoke(cli, ["replay", "r", "--allowed-tools", tool])
        assert result.exit_code == 1 and "rules" in result.stderr
    result = CliRunner().invoke(cli, ["replay", "r", "--allowed-tools", "Read"])
    assert result.exit_code == 0 and len(requests) == 1
    assert requests[0].allowed_tools == ["Read"] and requests[0].allowed_mcp_servers == []


@pytest.mark.parametrize("budget", ["-1", "nan", "inf", "0"])
def test_invalid_budget_prevents_run(history, requests, budget):
    history.create("r", "read", None)
    history.complete("r")
    result = CliRunner().invoke(cli, ["replay", "r", "--budget", budget])
    assert result.exit_code == 2 and "--budget" in result.stderr and not requests


def test_failed_replay_runs_once_and_preserves_existing_report(history, monkeypatch, tmp_path):
    history.create("r", "read", None)
    history.complete("r")
    report = tmp_path / "existing.md"
    report.write_text("unchanged")
    calls = []

    async def run(request, request_id):
        calls.append(request_id)
        yield '{"type":"error","error":"first failure"}'
        yield '{"type":"result","subtype":"error_max_turns","is_error":true}'

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
    result = CliRunner().invoke(cli, ["replay", "r", "-o", str(report)])
    assert len(calls) == 1 and result.exit_code == 1
    assert "first failure" in result.stderr and "Replay report" not in result.output
    assert report.read_text() == "unchanged"


def test_sdk_failure_includes_detail_without_a_success_report(history, monkeypatch):
    history.create("r", "read", None)
    history.complete("r")

    async def run(*args):
        yield '{"type":"result","subtype":"error_during_execution","errors":["No model"]}'

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
    result = CliRunner().invoke(cli, ["replay", "r"])
    assert result.exit_code == 1 and "No model" in result.stderr
    assert "Replay report" not in result.output
