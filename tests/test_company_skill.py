"""Verify the documented company-agent handoff with the real config and Bolt routing."""

import base64
import json
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from sandstorm.brain_extract import local_candidate
from sandstorm.cli import cli
from sandstorm.config import _build_agent_config, load_sandstorm_config
from sandstorm.files import _load_skills_dir
from sandstorm.triggers import load_triggers, render_prompt

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "company-agent"


@pytest.fixture
def project(tmp_path, monkeypatch):
    for name in ("sandstorm.json", "decision.json"):
        shutil.copyfile(EXAMPLE / name, tmp_path / name)
    shutil.copytree(EXAMPLE / "skills", tmp_path / "skills")
    monkeypatch.chdir(tmp_path)
    return json.loads((tmp_path / "decision.json").read_text())


def test_offline_preview_matches_reaction(project, monkeypatch):
    candidate = local_candidate(project["message"]["text"])
    assert candidate and candidate.certain and candidate.kind == "decision"
    assert "lockers" in candidate.tags
    for key in ("E2B_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    result = CliRunner().invoke(
        cli, ["trigger", "test", "rollout", "--dry-run", "--fixture", "decision.json"]
    )
    assert result.exit_code == 0, result.output
    config = load_sandstorm_config()
    assert config
    (trigger,) = load_triggers(config)
    assert trigger.channels == (project["channel"]["id"],)
    assert trigger.emoji == project["reaction"]
    expected = render_prompt(trigger.prompt, **project)
    assert expected in result.output
    assert "&lt;https://example.org/" in expected


def test_reaction_and_followup_deliver_drafts_to_the_decision_thread(
    project, tmp_path, monkeypatch
):
    pytest.importorskip("slack_bolt")
    from slack_sdk.web.async_client import AsyncWebClient

    from tests.test_slack_agent import SUCCESS, Workspace, message

    workspace = Workspace(monkeypatch, tmp_path)
    upload = AsyncMock()
    monkeypatch.setattr(AsyncWebClient, "files_upload_v2", upload)
    channel = project["channel"]["id"]
    decision = {**project["message"], "type": "message", "ts": "99.001"}
    reaction = {
        "type": "reaction_added",
        "item": {"type": "message", "channel": "COTHER", "ts": decision["ts"]},
        "reaction": project["reaction"],
        "event_ts": "100.001",
        "user": "U1",
    }
    workspace.send(reaction, event_id="ignored")
    assert not workspace.api("reactions.get")
    assert not workspace.runs

    config = load_sandstorm_config()
    assert config
    disk_skills = _load_skills_dir(config["skills_dir"])
    responses: dict = workspace.responses
    responses["reactions.get"] = {"message": decision, "channel": channel}
    reaction["item"]["channel"] = channel
    for index, name in enumerate(("rollout-plan.md", "rollout-check.md")):
        # Stand in for model output. Assert the file reaches the source thread as bytes.
        data = f"# {name}".encode()
        workspace.events = [
            SUCCESS,
            {"type": "file", "name": name, "data": base64.b64encode(data).decode()},
        ]
        if index == 0:
            workspace.send(reaction, event_id="plan")
        else:
            responses["conversations.replies"] = {"messages": [decision]}
            workspace.send(
                message(
                    "<@UBOT> Thread only: Check the rollout. Jo passed all 20 test scans.",
                    channel=channel,
                    thread_ts=decision["ts"],
                ),
                event_id="check",
            )
        request, run_id, options = workspace.runs[index]
        if index == 0:
            assert workspace.store.get(run_id).prompt == "[reaction: clipboard]"
            assert not workspace.store.get(run_id).raw_prompt
            assert "North depot" not in workspace.store._path.read_text()
        assert request.user_id == "U1"
        assert "North depot" in request.prompt
        assert not options.get("transient_context")
        agent, skills = _build_agent_config(request, config, disk_skills)
        assert agent["has_skills"] and set(skills) == {"decision-to-rollout"}
        assert "SKILL.md" in skills["decision-to-rollout"]
        assert set(agent["allowed_tools"]) == {"Read", "Write", "Skill"}
        assert not agent["mcp_servers"]
        upload.assert_awaited_once_with(
            channel=channel, thread_ts=decision["ts"], file=data, filename=name, title=name
        )
        upload.reset_mock()
    assert "Jo passed" in workspace.runs[1][0].prompt
    assert not workspace.api("assistant.search.context")
