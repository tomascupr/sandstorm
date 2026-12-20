"""Exercise Slack command routing with Bolt, including private preference ownership."""

import asyncio

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402

from sandstorm import slack_commands  # noqa: E402
from sandstorm.memory import MemoryStore  # noqa: E402
from tests.test_slack_agent import message  # noqa: E402
from tests.test_slack_knowledge import (  # noqa: E402
    command,
    member,
)
from tests.test_slack_knowledge import knowledge_workspace as knowledge_workspace


@pytest.fixture(autouse=True)
def preferences(tmp_path, monkeypatch):
    store = MemoryStore(tmp_path / "preferences.jsonl")
    monkeypatch.setattr(slack_commands, "memory_store", store)
    return store


def test_private_preference_search_and_scoped_removal(w, preferences):
    for name in ("/remember", "/team-remember", "/channel-remember"):
        receipt = command(w, "A phrase <@U1> & *literal*", channel="C1", name=name)
        assert receipt["response_type"] == "ephemeral" and "Saved" in receipt["text"]
        assert "phrase" not in receipt["text"]
    assert len(preferences.list("T1", "U2", channel_id="C1")) == 3
    view = command(w, "phrase", user="U1", channel="C1", name="/memories")
    assert view["response_type"] == "ephemeral"
    assert str(view["blocks"]).count("phrase") == 2
    assert "accessory" not in str(view)
    assert all(b["text"]["type"] == "plain_text" for b in view["blocks"])
    assert "No matching" in command(w, "phrase", channel="C1", user="U1", name="/forget")["text"]
    assert "Forgot 1" in command(w, "phrase team", channel="C1", name="/forget")["text"]
    assert "Forgot 1" in command(w, "user phrase", name="/forget")["text"]
    assert "No matching" in command(w, "phrase", name="/memories")["text"]


def test_team_preferences_require_a_verified_full_member(w, preferences):
    preferences.remember("T1", "U1", "internal text", scope="team")
    for result in ({"user": member("U2", is_restricted=True)}, {}, OSError("private detail")):
        w.responses["users.info"] = result
        assert "verified" in command(w, "add", name="/team-remember")["text"]
        assert "verified" in command(w, "team", name="/memories")["text"]
        assert "internal text" not in str(command(w, "", name="/memories"))
    assert len(preferences.list("T1", "U2")) == 1
    assert "Saved" in command(w, "personal", name="/remember")["text"]


def test_preference_buttons_are_private_confirmed_and_owner_only(w, preferences):
    for i in range(14):
        preferences.remember(
            "T1", "U2", f"Entry {i} " + "x" * 4000, scope="channel", channel_id="C1"
        )
    view = command(w, "channel", channel="C1", name="/memories")
    assert "12 of 14" in view["text"]
    assert all(len(b["text"]["text"]) <= 550 for b in view["blocks"])
    button = view["blocks"][1]["accessory"]
    assert button["confirm"]["confirm"]["text"] == "Forget"
    assert "Entry" not in str(button)

    def click(user="U2", channel="C1"):
        payload = {
            "type": "block_actions",
            "api_app_id": "A1",
            "team": {"id": "T1"},
            "user": {"id": user, "team_id": "T1"},
            "channel": {"id": channel},
            "actions": [button],
            "response_url": "https://hooks.slack.invalid/test",
        }
        request = AsyncBoltRequest(body=payload, mode="socket_mode")
        assert asyncio.run(w.app.async_dispatch(request)).status == 200
        return w.responded[-1]

    assert "Forgot" not in click(user="U1")["text"]
    assert "Forgot" not in click(channel="C2")["text"]
    assert "Forgot" in click()["text"]
    assert "Forgot" not in click()["text"]
    assert len(preferences.list("T1", "U2", channel_id="C1")) == 13


def test_save_failure_never_claims_success_or_discloses_details(w, preferences, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("internal path")

    monkeypatch.setattr(preferences, "remember", fail)
    reply = command(w, "private text", name="/remember")
    assert "couldn't save" in reply["text"]
    assert "internal path" not in str(reply) and "private text" not in str(reply)


def test_model_choice_is_scoped_to_the_requester_and_conversation(w):
    assert "single model" in command(w, "two words", name="/model")["text"]
    assert "sonnet" in command(w, "sonnet", name="/model")["text"]
    assert "default" in command(w, "", name="/model", user="U1")["text"]
    assert "default" in command(w, "", name="/model", channel="D2")["text"]
    w.send(message("Run the report", user="U2"))
    assert w.runs[-1][0].model == "sonnet"
    assert "default" in command(w, "reset", name="/model")["text"]
