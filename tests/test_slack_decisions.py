"""Exercise an invited public-channel decision, its private handoff and a cited check."""

import asyncio
import json
from pathlib import Path

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402

from sandstorm import slack  # noqa: E402
from sandstorm.brain import BrainStore  # noqa: E402
from tests.test_slack_agent import SUCCESS, message  # noqa: E402
from tests.test_slack_knowledge import (  # noqa: E402
    command,
    evidence,
    link,
    member,
)
from tests.test_slack_knowledge import knowledge_workspace as knowledge_workspace

SAMPLE = Path(__file__).resolve().parents[1] / "examples/company-agent/decision.json"


@pytest.fixture
def decision(w):
    sample = json.loads(SAMPLE.read_text())
    source = evidence(text=sample["message"]["text"])
    w.responses["reactions.get"] = {"message": source, "channel": "C1"}
    w.send(source)
    [fact] = BrainStore().search("T1", "lockers")
    assert fact.kind == "decision"
    return fact


def reply(text, ts="1720001300.000006", **fields):
    return {
        "type": "message",
        "thread_ts": evidence()["ts"],
        "user": "U4",
        "text": text,
        "ts": ts,
        **fields,
    }


def click(w, button, *, user="U1", trigger="trigger-1"):
    data = {
        "type": "block_actions",
        "api_app_id": "A1",
        "team": {"id": "T1"},
        "user": {"id": user, "team_id": "T1"},
        "channel": {"id": "C2"},
        "trigger_id": trigger,
        "actions": [button],
    }
    res = asyncio.run(w.app.async_dispatch(AsyncBoltRequest(body=data, mode="socket_mode")))
    assert res.status == 200


def test_private_buttons_and_progress_check(w, decision):
    # The user browses in a different channel. The work always goes to their DM.
    result = command(w, "lockers", channel="C2", user="U1")
    plan, check = result["blocks"][1]["elements"]
    assert "DM" in plan["text"]["text"]
    assert "lockers" not in str(plan)
    w.responses["chat.postMessage"] = {"channel": "D3", "ts": "1720001100.000002"}
    click(w, plan, user="U3", trigger="wrong")
    assert not w.runs and not w.api("chat.postMessage")
    click(w, plan)
    click(w, plan)
    assert len(w.runs) == 1
    assert w.api("chat.postMessage")[0]["channel"] == "U1"
    assert w.api("chat.startStream")[0]["channel"] == "D3"
    req, run_id, opts = w.runs[0]
    assert req.allowed_tools == [] and not opts["keep_alive"]
    assert "rollout plan" in req.prompt and "lockers" not in req.prompt
    assert "lockers" in opts["transient_context"]
    assert not w.store.get(run_id).sandbox_id
    assert not w.api("conversations.replies")

    passed = reply("Jo passed 20 test scans on 14 May.")
    w.responses["conversations.replies"] = {
        "messages": [
            reply("This is an earlier reply", "1720000100.0"),
            reply("unrelated", "1720001400.0", thread_ts="1720001001.1"),
            reply("Forwarded", "1720001301.0", bot_id="B1"),
            reply("Other workspace", "1720001302.0", team="T2"),
            reply("API key: skip", "1720001303.0"),
            reply("Support still needs to approve.", "1720001400.000055"),
            passed,
        ]
    }
    w.responses["chat.postMessage"] = {"channel": "D3", "ts": "1720001600.000003"}
    click(w, check, trigger="trigger-2")
    req, _, opts = w.runs[1]
    assert "No update means unknown" in req.prompt
    assert not opts.get("sandbox_id") and not req.resume
    assert "Jo passed" not in req.prompt
    data = json.loads(opts["transient_context"])
    assert [item["content"] for item in data[1:]] == [
        passed["text"],
        "Support still needs to approve.",
    ]
    first, verify = w.api("conversations.replies")
    assert first == verify and first["ts"] == decision.message_ts and first["channel"] == "C1"
    assert link("C1", passed["ts"]) in str(w.api("chat.stopStream")[-1])
    assert "Jo passed" not in w.store._path.read_text()
    assert not w.api("assistant.search.context")


def test_disabled_learning_does_not_offer_an_uninstalled_brain_command(w, decision, monkeypatch):
    monkeypatch.setenv("SANDSTORM_SLACK_BRAIN", "0")
    w.app = slack.create_slack_app(process_before_response=True)
    w.send(message(f"Plan {decision.id}"), event_id="disabled")
    [notice] = w.api("chat.postEphemeral")
    assert "disabled" in notice["text"] and "/brain" not in notice["text"]
    assert not w.runs


def test_progress_check_can_attribute_a_first_person_update(w, decision):
    w.responses["users.info"] = lambda p: {
        "user": member(p["user"], profile={"display_name": "Emma" if p["user"] == "U4" else ""})
    }
    w.responses["conversations.replies"] = {"messages": [reply("I have the permits.")]}
    w.send(message(f"Check {decision.id}", ts="1720002000.000001"), event_id="check")
    _, update = json.loads(w.runs[0][2]["transient_context"])
    assert update["author"] == "Emma" and update["content"] == "I have the permits."
    assert w.store.list()[0]["status"] == "completed"
    assert "Emma" not in w.store._path.read_text()


def test_plan_only_visible_in_source_or_dm_and_follows_corrections(w, decision):
    prompt = f"Plan {decision.id}"
    w.send(message(prompt, channel="C2"), event_id="other")
    w.send(message(prompt, channel="C1"), event_id="external", is_ext_shared_channel=True)
    assert not w.runs
    assert len(w.api("chat.postEphemeral")) == 2
    assert "Updated" in command(w, f"correct {decision.id} Pilot now covers 12 lockers.")["text"]
    w.send(message(prompt, channel="C1", thread_ts="98.001"), event_id="internal")
    assert not w.api("conversations.replies")
    [source] = json.loads(w.runs[0][2]["transient_context"])
    assert "12 lockers" in source["content"] and "20 customers" not in source["content"]
    assert "corrected" in source["source"]
    assert "Forgot" in command(w, f"forget {decision.id}")["text"]
    w.send(message(prompt), event_id="gone")
    assert len(w.runs) == 1


@pytest.mark.parametrize("reason", ["guest", "stale", "route"])
def test_private_button_does_not_run_on_changed_access_or_bad_dm(w, decision, reason):
    plan = command(w, "lockers", user="U1")["blocks"][1]["elements"][0]
    if reason == "guest":
        w.responses["users.info"] = {"user": member(is_restricted=True)}
    elif reason == "stale":
        BrainStore().forget("T1", decision.id, user_id="U2")
    else:
        w.responses["chat.postMessage"] = {"channel": "C3", "ts": "1720000101.1"}
    click(w, plan)
    assert not w.runs
    assert not w.api("chat.startStream")


def test_changed_update_withholds_entire_progress_check(w, decision, monkeypatch):
    w.responses["conversations.replies"] = {"messages": [reply("Support signed off.")]}

    async def delayed(request, run_id, **kwargs):
        w.responses["conversations.replies"] = {"messages": []}
        yield json.dumps({**SUCCESS, "result": "Incorrect approval"})

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", delayed)
    w.send(message(f"Check {decision.id}"), event_id="review")
    assert "Incorrect approval" not in str(w.calls)
    assert w.store.list()[0]["error"] == "source_changed"


def test_check_refuses_an_incomplete_page(w, decision):
    w.responses["conversations.replies"] = {"messages": [], "has_more": True}
    w.send(message(f"Check {decision.id}"), event_id="truncated")
    assert not w.runs and w.api("chat.postEphemeral")
