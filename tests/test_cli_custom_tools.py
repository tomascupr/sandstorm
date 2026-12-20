"""CLI integration guidance must match the effective sandbox permissions."""

import json

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli
from sandstorm.config import _build_agent_config
from sandstorm.models import QueryRequest

ADD_INTERNAL = ["add", "--custom", "internal", "--package", "example-package"]


def test_restricted_starter_reports_disabled_tools_and_how_to_enable_one(
    monkeypatch, tmp_path, test_env
):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(cli, ["init", "support-triage", "sup"]).exit_code == 0
    monkeypatch.chdir(tmp_path / "sup")
    project = tmp_path / "sup" / "sandstorm.json"
    initial = json.loads(project.read_text())["allowed_tools"]
    request = QueryRequest(prompt="Triage the queue")
    for args in (ADD_INTERNAL, ADD_INTERNAL, [*ADD_INTERNAL, "--force"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert "disabled" in result.output and "allowed_tools" in result.output
        assert "mcp__internal__<tool>" in result.output
        assert "mcp__internal__*" not in result.output
        config = json.loads(project.read_text())
        assert config["allowed_tools"] == initial
        assert "internal" in config["mcp_servers"]
        agent, _ = _build_agent_config(request, config, {})
        assert not agent["mcp_servers"]

    config["allowed_tools"].append("mcp__internal__list_tickets")
    project.write_text(json.dumps(config))
    result = runner.invoke(cli, ADD_INTERNAL)
    assert result.exit_code == 0 and "disabled" not in result.output
    assert json.loads(project.read_text()) == config
    agent, _ = _build_agent_config(request, config, {})
    assert "internal" in agent["mcp_servers"]
    assert agent["allowed_tools"] == [*initial, "mcp__internal__list_tickets"]


@pytest.mark.parametrize(
    ("tools", "enabled"),
    [
        (None, True),
        ([], False),
        (["mcp__internal_docs__read"], False),
        (["mcp__internal"], True),
        (["mcp__internal__*"], True),
    ],
)
def test_custom_install_preserves_existing_permissions(
    monkeypatch, tmp_path, test_env, tools, enabled
):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "sandstorm.json"
    project.write_text(json.dumps({"allowed_tools": tools} if tools is not None else {}))
    result = CliRunner().invoke(cli, ADD_INTERNAL)
    assert result.exit_code == 0, result.output
    assert ("disabled" not in result.output) == enabled
    config = json.loads(project.read_text())
    assert config.get("allowed_tools") == tools
    agent, _ = _build_agent_config(QueryRequest(prompt="test"), config, {})
    assert ("internal" in agent["mcp_servers"]) == enabled
