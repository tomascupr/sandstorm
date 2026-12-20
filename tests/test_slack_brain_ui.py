"""Exercise native Home, search, correction and removal through the real Bolt dispatcher."""

import asyncio
import json

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402
from slack_sdk.models.views import View  # noqa: E402

from sandstorm.brain import BrainStore  # noqa: E402
from tests.test_slack_knowledge import (  # noqa: E402
    command,
    evidence,
    member,
)
from tests.test_slack_knowledge import knowledge_workspace as knowledge_workspace


def dispatch(w, *, user="U2", **data):
    body = {
        "api_app_id": "A1",
        "user": {"id": user, "team_id": "T1"},
        "team": {"id": "T1"},
        "trigger_id": "trigger-001",
        **data,
    }
    request = AsyncBoltRequest(body=body, mode="socket_mode")
    result = asyncio.run(w.app.async_dispatch(request))
    assert result.status == 200
    return json.loads(result.body) if result.body else None


def click(w, button, **kw):
    return dispatch(w, type="block_actions", actions=[button], **kw)


def submit(w, view, text, **kw):
    field = next(block for block in view["blocks"] if block["type"] == "input")
    state = {"values": {field["block_id"]: {"text": {"type": "plain_text_input", "value": text}}}}
    return dispatch(w, type="view_submission", view={**view, "state": state}, **kw)


def current(w):
    result = w.api("views.update")[-1]
    assert result["view_id"] == "V2"
    View(**result["view"]).validate_json()
    return {**result["view"], "id": "V2", "hash": "new-hash"}


def actions(view):
    return {
        item["action_id"]: item
        for block in view["blocks"]
        if block["type"] == "actions"
        for item in block["elements"]
    }


@pytest.fixture
def entry(w):
    w.responses["views.open"] = {"view": {"id": "V2", "hash": "first-hash"}}
    w.send(evidence())
    return BrainStore().search("T1", "")[0]


def test_browse_and_search_from_home_with_no_sandbox_or_public_reply(w, entry):
    w.send(
        {"type": "app_home_opened", "user": "U2", "channel": "D1", "tab": "home"}, event_id="Ev2"
    )
    home = w.api("views.publish")[-1]["view"]
    browse = next(
        b["accessory"]
        for b in home["blocks"]
        if b.get("accessory", {}).get("action_id") == "sandstorm_browse"
    )
    click(w, browse, view={**home, "id": "VH"})
    assert w.api("views.open")[0]["trigger_id"] == "trigger-001"
    assert w.api("views.update")[0]["hash"] == "first-hash"
    view = current(w)
    assert "Friday" in str(view) and entry.id in str(view)
    assert "sandstorm_decision_check" in actions(view)
    assert "sandstorm_brain_correct" in actions(view)
    assert "Friday" not in str(actions(view))
    ack = submit(w, view, "missing")
    assert ack["response_action"] == "update"
    assert "No matching" in str(current(w))
    submit(w, current(w), "Atlas")
    assert "Friday" in str(current(w))
    assert not w.runs and not w.api("chat.postMessage")


def test_correction_is_verified_and_stale_buttons_cannot_undo_it(w, entry):
    buttons = actions(command(w, "Atlas"))
    forget = buttons["sandstorm_brain_forget"]
    assert forget["confirm"]["confirm"]["text"] == "Forget"
    click(w, buttons["sandstorm_brain_correct"])
    form = current(w)
    assert "Friday" in str(form) and "Friday" not in form["private_metadata"]
    assert submit(w, form, "secret: avoid")["response_action"] == "errors"
    assert not BrainStore().get("T1", entry.id).corrected_by
    assert submit(w, form, "Atlas now starts Monday")["response_action"] == "update"
    assert "Updated" in str(current(w))
    assert BrainStore().get("T1", entry.id).text == "Atlas now starts Monday"
    click(w, forget, view=form)
    assert "changed" in str(current(w))
    submit(w, form, "Override the newer revision")
    assert "changed" in str(current(w))
    assert "Monday" in BrainStore().get("T1", entry.id).text
    buttons = actions(command(w, "Atlas"))
    click(w, buttons["sandstorm_brain_forget"], response_url="https://hooks.slack.invalid/test")
    assert w.responded[-1]["response_type"] == "ephemeral" and w.responded[-1]["replace_original"]
    assert "Forgot" in w.responded[-1]["text"]
    assert BrainStore().get("T1", entry.id) is None
    w.send(evidence(), event_id="retry")
    assert not BrainStore().search("T1", "")


def test_current_actor_is_checked_for_buttons_and_submissions(w, entry):
    assert "sandstorm_brain_forget" not in actions(command(w, "Atlas", user="U1"))
    mine = actions(command(w, "Atlas"))
    click(w, mine["sandstorm_brain_correct"], user="U1")
    assert "Friday" not in str(current(w))
    click(w, mine["sandstorm_brain_correct"])
    editor = current(w)
    submit(w, editor, "Other actor", user="U1")
    assert BrainStore().get("T1", entry.id) == entry
    w.responses["users.info"] = lambda p: {"user": member(p["user"], is_restricted=True)}
    submit(w, editor, "Changed access")
    assert BrainStore().get("T1", entry.id) == entry
    w.responses["users.info"] = lambda p: {"user": member(p["user"], is_admin=True)}
    admin = actions(command(w, "Atlas", user="U3"))
    click(w, admin["sandstorm_brain_correct"], user="U3", view=editor)
    assert current(w)["private_metadata"] != editor["private_metadata"]
    submit(w, current(w), "Atlas is approved for Tuesday", user="U3")
    assert BrainStore().get("T1", entry.id).corrected_by == "U3"


def test_review_started_from_home_shows_where_to_follow_progress(w, entry):
    click(w, {"type": "button", "action_id": "sandstorm_browse", "value": "recent"})
    modal = current(w)
    review = actions(modal)["sandstorm_decision_plan"]
    w.responses["chat.postMessage"] = {"channel": "D3", "ts": "1720001100.000002"}
    click(w, review, view=modal)
    assert "Open Messages" in str(current(w))
    assert w.api("chat.postMessage")[0]["channel"] == "U2"
    assert w.api("chat.startStream")[0]["channel"] == "D3"
    assert entry.id in str(w.runs[0][2]["transient_context"])


def test_edited_slack_source_or_closed_modal_keeps_private_results_private(w, entry):
    click(w, actions(command(w, "Atlas"))["sandstorm_brain_correct"])
    editor = current(w)
    modified = {**evidence(), "edited": {"ts": "1720001100.1234"}}
    w.responses["reactions.get"] = {"message": modified, "channel": "C1"}
    submit(w, editor, "Obsolete")
    assert "changed" in str(current(w))
    assert not BrainStore().get("T1", entry.id)
    w.responses["views.update"] = RuntimeError("modal closed")
    click(w, {"type": "button", "action_id": "sandstorm_browse", "value": "recent"})
    assert not w.api("chat.postMessage") and not w.runs
