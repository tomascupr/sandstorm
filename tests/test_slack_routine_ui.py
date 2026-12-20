"""Exercise private scheduling and controls through Slack Bolt with fake network calls."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402
from slack_sdk.models.blocks import Block  # noqa: E402

from sandstorm.routines import RoutineStore  # noqa: E402
from tests.slack_workspace import action, command, member, message, public  # noqa: E402
from tests.slack_workspace import knowledge_workspace as knowledge_workspace

NOW = int(datetime(2026, 6, 8, 6, 30, tzinfo=UTC).timestamp())


@pytest.fixture(autouse=True)
def store(w, monkeypatch):
    monkeypatch.setattr("sandstorm.slack_routine_ui.time", lambda: NOW)
    monkeypatch.setenv("SANDSTORM_ROUTINE_TOOLS", "WebSearch")
    w.responses["conversations.members"] = {"members": ["U1", "UBOT"]}
    w.responses["users.info"] = lambda p: {"user": member(p["user"], tz="Europe/Prague")}
    return RoutineStore()


def schedule(w, text="", *, user="U1", channel="C1"):
    reply = command(w, text, name="/routine", user=user, channel=channel)
    assert reply["response_type"] == "ephemeral"
    return reply


def buttons(reply):
    return {
        item["action_id"].removeprefix("sandstorm_routine_"): item
        for block in reply["blocks"]
        if block["type"] == "actions"
        for item in block["elements"]
    }


def click(w, button, **kw):
    before = len(w.responded)
    asyncio.run(action(w, button, **kw))
    assert len(w.responded) == before + 1
    result = w.responded[-1]
    assert result["response_type"] == "ephemeral"
    return result


def test_preview_is_private_and_never_uses_the_original_thread_by_default(w, store):
    task = "review <!channel> and <@U2>"
    w.send(message(f"<@UBOT> Every weekday at 9am {task}", channel="C1", thread_ts="90.001"))
    preview = w.api("chat.postEphemeral")[-1]
    assert (preview["channel"], preview["user"]) == ("C1", "U1")
    assert all(
        line in str(preview)
        for line in (
            "by DM",
            "Every weekday at 09:00",
            "08 Jun 2026",
            "Europe/Prague",
            "without the original thread",
            "WebSearch",
        )
    )
    assert {"type": "plain_text", "text": task} in [b.get("text") for b in preview["blocks"]]
    assert task not in str(buttons(preview)) and task not in preview["text"]
    assert not store.list("T1", "U1") and not w.runs and not w.api("chat.postMessage")
    confirm = buttons(preview)["confirm"]
    for who in ({"user": "U2"}, {"team": "T2"}):
        assert not click(w, confirm, **who).get("replace_original")
    for value in (None, {}, "junk", confirm["value"] + "0"):
        assert not click(w, {**confirm, "value": value}).get("replace_original")
    assert not store.list("T1", "U1")
    assert click(w, confirm)["replace_original"]
    assert "already used" in click(w, confirm)["text"]
    (saved,) = store.list("T1", "U1")
    assert (saved.channel, saved.thread_ts, saved.next_at) == ("", "", NOW + 1800)
    assert saved.prompt == task and not saved.reminder


def test_reminders_are_literal_and_require_timely_confirmation(w, store, monkeypatch):
    w.send(message("Remind me in 30 minutes to check the forecast"))
    preview = w.api("chat.postMessage")[-1]
    assert preview["channel"] == "D1" and preview["thread_ts"] == "100.001"
    assert "No model" in str(preview) and "WebSearch" not in str(preview)
    assert "Cancelled" in click(w, buttons(preview)["discard"])["text"]
    assert "already used" in click(w, buttons(preview)["confirm"])["text"]
    later = buttons(schedule(w, "in 2 hours check progress"))["confirm"]
    soon = buttons(schedule(w, "in 1 minute check progress"))["confirm"]
    monkeypatch.setattr("sandstorm.slack_routine_ui.time", lambda: NOW + 60)
    assert "expired" in click(w, soon)["text"]
    monkeypatch.setattr("sandstorm.slack_routine_ui.time", lambda: NOW + 600)
    assert "expired" in click(w, later)["text"]
    assert not store.list("T1", "U1") and not w.runs


def test_explicit_here_preserves_thread_and_rechecks_membership(w, store):
    w.send(
        message(
            "<@UBOT> Schedule here in 2 hours check progress", channel="C1", thread_ts="90.001"
        )
    )
    preview = w.api("chat.postEphemeral")[-1]
    assert "thread in <#C1>" in str(preview) and "and the original thread" in str(preview)
    confirm = buttons(preview)["confirm"]
    w.responses["conversations.members"] = {"members": []}
    assert "public channel" in click(w, confirm)["text"]
    assert not store.list("T1", "U1")
    w.responses["conversations.members"] = {"members": ["U1"]}
    actions = buttons(click(w, confirm))
    (saved,) = store.list("T1", "U1")
    assert (saved.channel, saved.thread_ts) == ("C1", "90.001")
    w.responses["conversations.info"] = {"channel": public(is_shared=True)}
    assert "public channel" in click(w, actions["run"])["text"]
    paused = click(w, actions["pause"])
    assert "public channel" in click(w, buttons(paused)["resume"])["text"]
    click(w, buttons(paused)["delete"])
    assert not store.list("T1", "U1")


def test_here_never_falls_back_to_dm(w, store):
    request = "here remind me in 2 hours to review estimates"
    assert "public channel" in schedule(w, request, channel="D1")["text"]
    w.send(message("<@UBOT> Schedule " + request, channel="C1"), is_ext_shared_channel=True)
    assert "public channel" in w.api("chat.postEphemeral")[-1]["text"]
    assert not w.api("chat.postMessage") and not w.runs
    for info in (public(is_private=True), public(is_member=False), public(is_shared=True)):
        w.responses["conversations.info"] = {"channel": info}
        assert "public channel" in schedule(w, request)["text"]
    w.responses["conversations.info"] = {"channel": public()}
    saved = click(w, buttons(schedule(w, request))["confirm"])
    (r,) = store.list("T1", "U1")
    assert r.reminder and r.prompt == "review estimates" and r.channel == "C1"
    assert "credits" not in str(buttons(saved)["run"]["confirm"])


def test_owner_only_controls_version_stale_clicks_and_show_status(w, store):
    preview = schedule(w, "follow up in 2 hours on the backlog")
    initial = buttons(click(w, buttons(preview)["confirm"]))
    assert "credits" in str(initial["run"]["confirm"]) and "one-time" in str(initial["run"])
    assert "confirm" in initial["delete"]
    assert not click(w, initial["pause"], user="U2").get("replace_original")
    paused = buttons(click(w, initial["pause"]))
    assert set(paused) == {"resume", "delete"}
    resumed = buttons(click(w, paused["resume"]))
    assert not click(w, initial["delete"]).get("replace_original")
    reply = click(w, resumed["run"])
    assert "Queued" in reply["text"] and "run" not in buttons(reply)
    (queued,) = store.list("T1", "U1")
    assert queued.next_at == NOW and queued.prompt == "Follow up on the backlog"
    running = store.claim(queued, now=NOW)
    assert running and not buttons(schedule(w))
    assert store.finish(running, now=NOW, status="done")
    listed = schedule(w, "list")
    assert "Last run" in str(listed) and "done" in str(listed)
    assert set(buttons(listed)) == {"delete"}
    click(w, buttons(listed)["delete"])
    assert not store.list("T1", "U1")


def test_management_views_are_private_bounded_and_valid_slack_blocks(w, store):
    assert "Remind me" in str(schedule(w))
    click(w, buttons(schedule(w, "every Monday at 10am review forecasts"))["confirm"])
    (saved,) = store.list("T1", "U1")
    for i in range(9):
        assert store.add(replace(saved, id=str(i)))
    assert "10 saved routines" in click(w, buttons(schedule(w, "in 2h test"))["confirm"])["text"]
    assert "forecasts" not in str(schedule(w, user="U2"))
    w.send(message("My routines"))
    w.send(message("<@UBOT> list routines", channel="C1"), event_id="Ev2")
    w.send(
        {"type": "app_home_opened", "user": "U1", "channel": "D1", "tab": "home"}, event_id="Ev3"
    )
    view = w.api("views.publish")[-1]["view"]
    home_button = next(
        b["accessory"]
        for b in view["blocks"]
        if b.get("accessory", {}).get("action_id") == "sandstorm_routines_home"
    )
    body = {
        "type": "block_actions",
        "api_app_id": "A1",
        "user": {"id": "U1", "team_id": "T1"},
        "team": {"id": "T1"},
        "actions": [home_button],
        "view": {**view, "id": "VH"},
    }
    request = AsyncBoltRequest(body=body, mode="socket_mode")
    assert asyncio.run(w.app.async_dispatch(request)).status == 200
    dm, home = w.api("chat.postMessage")
    assert dm["channel"] == "D1" and home["channel"] == "U1"
    assert dm["blocks"] == home["blocks"] == w.api("chat.postEphemeral")[-1]["blocks"]
    assert len(dm["blocks"]) <= 50 and str(dm).count("review forecasts") == 10
    for block in Block.parse_all(dm["blocks"]):
        block.validate_json()
    assert not w.runs


def test_errors_never_echo_credentials_or_start_agent_work(w):
    assert "Start with a time" in schedule(w, "unsupported")["text"]
    assert "1,500" in schedule(w, "in 1h " + "word " * 400)["text"]
    w.send(message("in 1h check password=hidden"))
    reply = w.api("chat.postMessage")[-1]
    assert "credentials" in reply["text"] and "hidden" not in str(reply)
    w.responses["users.info"] = {"user": member(is_restricted=True)}
    assert "membership" in schedule(w, "in 2h check")["text"]
    assert "membership" in schedule(w)["text"]
    assert not w.runs


def test_scheduled_tasks_disclose_cost_and_skip_attachments_and_personal_apps(w, monkeypatch):
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "WebSearch")
    w.send(message("Tomorrow at 9am compare quotes", files=[{"id": "F1"}]))
    preview = w.api("chat.postMessage")[-1]
    terms = ("credits", "attached files", "personal apps", "approvals")
    assert all(term in str(preview) for term in terms)
    assert not w.api("files.info") and not w.runs
    for task in ("in 1h My Gmail: summarize inbox", "follow up in 1h on my Linear: triage"):
        assert "live DMs" in schedule(w, task)["text"]
    assert "Schedule" in str(buttons(schedule(w, "Remind me in 1h My Gmail: check replies")))


def test_past_one_off_cannot_resume_and_missing_time_zone_keeps_delete_available(w, store):
    click(w, buttons(schedule(w, "in 2 hours check progress"))["confirm"])
    (saved,) = store.list("T1", "U1")
    assert store.change(saved, "delete", now=NOW)
    assert store.add(replace(saved, tz="Missing/Zone", next_at=NOW))
    stale = store.claim(store.list("T1", "U1")[0], now=NOW)
    assert stale and store.finish(stale, now=NOW, status="failed")
    listed = schedule(w)
    assert "failed" in str(listed) and "UTC" in str(listed) and "time has passed" in str(listed)
    assert set(buttons(listed)) == {"delete"}


def test_ordinary_requests_still_reach_the_agent(w):
    w.send(message("Schedule a meeting for next Thursday"))
    assert len(w.runs) == 1
