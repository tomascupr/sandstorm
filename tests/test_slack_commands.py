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
    monkeypatch.setattr("sandstorm.slack_context.memory_store", store)
    monkeypatch.setattr("sandstorm.config.memory_store", store)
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


@pytest.mark.parametrize(
    ("channel", "shared", "member_ok", "expected"),
    [
        ("D1", False, True, {"team", "channel", "user"}),
        ("D1", False, False, {"user", "channel"}),
        ("C1", False, True, {"team", "channel"}),
        ("C1", False, False, {"channel"}),
        ("C1", True, True, {"channel"}),
    ],
)
def test_sandbox_memory_matches_verified_audience(
    w, preferences, channel, shared, member_ok, expected
):
    from sandstorm.config import _build_agent_config

    for scope in ("user", "team", "channel"):
        preferences.remember("T1", "U1", f"saved-{scope}", scope=scope, channel_id=channel)
    if not member_ok:
        w.responses["users.info"] = RuntimeError("offline")
    w.send(message("Run the report", channel=channel), is_ext_shared_channel=shared)
    request, _, _ = w.runs[0]
    assert {m.scope for m in request._memories} == expected
    config, _ = _build_agent_config(request, {}, {})
    for scope in ("team", "channel", "user"):
        assert (f"saved-{scope}" in config["system_prompt"]) == (scope in expected)
    assert "saved-" not in w.store._path.read_text()
    assert "saved-" not in request.model_dump_json()


def test_forgetting_a_preference_invalidates_the_thread_sandbox_after_restart(w, monkeypatch):
    from sandstorm import slack
    from sandstorm.config import _build_agent_config
    from sandstorm.store import RunStore

    command(w, "show all costs", name="/remember", user="U1")
    w.send(message())
    previous = w.runs[-1][0]
    assert "show all costs" in _build_agent_config(previous, {}, {})[0]["system_prompt"]
    w.send(message("Second", ts="101.123", thread_ts="100.001"), event_id="Ev2")
    assert w.runs[-1][2]["sandbox_id"] == "sandbox-1"
    command(w, "costs", name="/forget", user="U1")
    assert "show all costs" not in _build_agent_config(previous, {}, {})[0]["system_prompt"]
    monkeypatch.setattr(slack, "run_store", RunStore(w.store._path))
    w.send(message("Third", ts="102.123", thread_ts="100.001"), event_id="Ev3")
    request, _, options = w.runs[-1]
    assert not request.resume and options["sandbox_id"] is None
    assert request._memories == ()


def test_loss_of_team_access_prevents_reuse_of_authorized_session(w, preferences):
    preferences.remember("T1", "U2", "team setting", scope="team")
    w.send(message())
    w.responses["users.info"] = {"user": member("U1", is_restricted=True)}
    w.send(message("Second", ts="101.123", thread_ts="100.001"), event_id="Ev2")
    request, _, options = w.runs[-1]
    assert not request.resume and options["sandbox_id"] is None
    assert request._memories == ()


def test_home_forget_refresh_and_failure_through_bolt(w, preferences, monkeypatch):
    from slack_sdk.models.views import View

    from tests.test_slack_agent import action

    monkeypatch.setattr("sandstorm.app_home.memory_store", preferences)
    saved = preferences.remember("T1", "U1", "My preference")
    w.send({"type": "app_home_opened", "user": "U1", "channel": "D1", "tab": "home"})
    view = w.api("views.publish")[-1]["view"]
    View(**view).validate_json()
    buttons = {
        b["accessory"]["action_id"]: b["accessory"] for b in view["blocks"] if "accessory" in b
    }
    forget = buttons["sandstorm_forget_memory"]
    assert forget["confirm"] and forget["value"] == saved.id
    asyncio.run(action(w, forget, user="U2"))
    assert not saved.deleted and "My preference" not in str(w.api("views.publish")[-1])
    with monkeypatch.context() as patch:

        def fail(*args, **kwargs):
            raise OSError("private path")

        patch.setattr(preferences, "forget_by_id", fail)
        asyncio.run(action(w, forget))
        assert not saved.deleted and "couldn't remove" in str(w.api("views.publish")[-1])
        assert "private path" not in str(w.api("views.publish")[-1])
    asyncio.run(action(w, forget))
    assert saved.deleted and "Forgot this preference" in str(w.api("views.publish")[-1])
    asyncio.run(action(w, buttons["sandstorm_refresh_home"]))
    assert "My preference" not in str(w.api("views.publish")[-1])


def test_home_cancel_requires_own_run_in_the_current_workspace(w):
    from sandstorm import cancellation
    from tests.test_slack_agent import action

    w.store.create(
        "running", "work", "sonnet", team_id="T1", user_id="U1", slack_workspace_id="T1"
    )
    signal = cancellation.register_run("running")
    try:
        button = {"action_id": "sandstorm_cancel_run", "value": "running"}
        asyncio.run(action(w, button, user="U2"))
        assert not signal.is_set()
        asyncio.run(action(w, button))
        assert signal.is_set()
        view = w.api("views.publish")[-1]["view"]
        assert "Stop requested" in str(view) and "sandstorm_cancel_run" not in str(view)
    finally:
        cancellation.unregister_run("running")
