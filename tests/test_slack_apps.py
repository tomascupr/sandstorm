"""Exercise Slack personal lookups, consent views and account boundaries through Bolt."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402
from slack_sdk.models.views import View  # noqa: E402

from sandstorm import slack_apps  # noqa: E402
from sandstorm.personal_apps import AppError  # noqa: E402
from tests.slack_workspace import SUCCESS, action, assistant, member, message  # noqa: E402
from tests.slack_workspace import knowledge_workspace as knowledge_workspace


@pytest.fixture
def service(w, monkeypatch):
    monkeypatch.setenv("SANDSTORM_COMPOSIO_API_KEY", "host-only")
    session = SimpleNamespace(
        is_active=AsyncMock(return_value=True),
        tools=[{"name": "LINEAR_SEARCH_ISSUES"}],
        execute=AsyncMock(return_value="private material"),
    )
    apps = SimpleNamespace(
        slugs=("linear", "gmail", "googlecalendar", "asana"),
        connected=AsyncMock(return_value={"linear"}),
        open=AsyncMock(return_value=session),
        connect=AsyncMock(return_value="https://connect.composio.dev/link/private"),
        disconnect=AsyncMock(),
    )
    monkeypatch.setattr(slack_apps, "PersonalApps", lambda key: apps)
    w.responses["views.open"] = w.responses["views.update"] = {
        "view": {"id": "V1", "hash": "1", "callback_id": "sandstorm_apps"},
    }
    return apps


def manage(w, button=None, *, user="U1", team="T1"):
    payload = {"api_app_id": "A1", "trigger_id": "trigger"}
    if button:
        payload.update(
            type="block_actions",
            user={"id": user, "team_id": team},
            team={"id": team},
            actions=[button],
            view={
                "id": "V1",
                "hash": "1",
                "type": "modal",
                "callback_id": "sandstorm_apps",
            },
        )
    else:
        payload.update(
            command="/my-apps",
            text="",
            channel_id="C1",
            team_id=team,
            user_id=user,
            response_url="https://hooks.slack.invalid/test",
        )
    response = asyncio.run(
        w.app.async_dispatch(AsyncBoltRequest(body=payload, mode="socket_mode"))
    )
    assert response.status == 200
    view = w.api("views.update")[-1]["view"]
    View(**view).validate_json()
    return view


def test_private_connect_refresh_and_disconnect(w, service):
    listing = manage(w)
    service.connected.assert_awaited_once_with("T1", "U1")
    assert "Linear  ·  Connected" in str(listing)
    disconnect, connect = [b["accessory"] for b in listing["blocks"][2:4]]
    assert disconnect["confirm"]["style"] == "danger"
    auth = manage(w, connect)
    service.connect.assert_awaited_once_with("T1", "U1", "gmail")
    link = auth["blocks"][0]["accessory"]
    assert link["url"] == service.connect.return_value and link["value"] == "open"
    manage(w, auth["blocks"][1]["accessory"])
    assert "Disconnected Linear" in str(manage(w, disconnect))
    service.disconnect.assert_awaited_once_with("T1", "U1", "linear")
    assert not w.api("chat.postMessage") and not w.responded and not w.runs
    assert "host-only" not in str(w.calls)


def test_closed_or_stale_modal_does_not_change_connection(w, service):
    w.responses["views.update"] = RuntimeError("hash_conflict")
    manage(w, {"action_id": "sandstorm_apps_disconnect", "value": "linear"})
    service.disconnect.assert_not_awaited()
    assert not w.api("chat.postMessage")


def test_foreign_actor_and_unknown_toolkit_rejected(w, service):
    button = {"action_id": "sandstorm_apps_connect", "value": "linear"}
    assert "membership" in str(manage(w, button, team="T2"))
    assert "available" in str(manage(w, {**button, "value": "unlisted"}))
    service.connect.assert_not_awaited()
    assert not w.api("chat.postMessage")


def test_home_action_and_modal_failure_are_private(w, service):
    w.send({"type": "app_home_opened", "tab": "home", "user": "U1"})
    home = w.api("views.publish")[0]["view"]
    [button] = [
        b["accessory"]
        for b in home["blocks"]
        if b.get("accessory", {}).get("action_id") == "sandstorm_apps_home"
    ]
    service.connected.side_effect = RuntimeError("provider raw error")
    view = manage(w, button)
    assert "try /my-apps" in str(view).lower()
    assert "provider raw error" not in str(w.calls)
    assert not w.api("chat.postMessage")


@pytest.mark.parametrize(
    ("name", "slug"),
    [
        ("Linear", "linear"),
        ("NOTION", "notion"),
        ("Google Calendar", "googlecalendar"),
        ("Calendar", "googlecalendar"),
        ("Drive", "googledrive"),
        ("Gmail", "gmail"),
        ("Sheets", "googlesheets"),
        ("Docs", "googledocs"),
        ("Asana", "asana"),
    ],
)
def test_explicit_app_prefix(name, slug):
    assert slack_apps.app_request(f"My {name}:  check work") == (slug, "check work")
    assert not slack_apps.app_request(f"Ask {name} about this")


@pytest.mark.parametrize("mention", ["", "<@UBOT> ", "<@UBOT|alias> "])
def test_personal_lookup_is_read_only_and_excluded_from_history(w, service, mention):
    w.events = [
        assistant("intermediate"),
        {"type": "file", "data": "YQ=="},
        {**SUCCESS, "result": "personal answer <@U2>", "session_id": "private session"},
    ]
    original = message(mention + "My Linear: biggest blocker", ts="102.1", thread_ts="100.1")
    w.send(original)
    service.open.assert_awaited_once_with("T1", "U1", "linear")
    service.open.return_value.is_active.assert_awaited_once()
    request, run_id, controls = w.runs[0]
    assert request.prompt == "biggest blocker" and request.allowed_tools == []
    assert request._memories == () and not request._channel_instructions and not request.resume
    assert not controls["keep_alive"] and not controls["sandbox_id"]
    assert controls["personal_tools"].tools == service.open.return_value.tools
    assert not w.api("conversations.replies") and not w.api("assistant.search.context")
    assert not w.api("files.upload") and not w.chunks()
    [post] = w.api("chat.postMessage")
    assert post["channel"] == "D1" and post["thread_ts"] == "100.1"
    assert post["blocks"][0]["text"] == {"type": "plain_text", "text": "personal answer <@U2>"}
    assert "personal answer" not in post["text"] and "intermediate" not in str(w.calls)
    saved = w.store.get(run_id)
    assert saved.prompt == "[personal app lookup]" and not saved.raw_prompt
    assert not saved.agent_session_id and not saved.sandbox_id
    assert "biggest blocker" not in str(w.calls)
    w.responses["conversations.replies"] = {"messages": [original, {**post, "user": "UBOT"}]}
    w.events = [{**SUCCESS, "result": "next result"}]
    w.send(message("What can you do?", ts="104.1", thread_ts="100.1"), event_id="Ev2")
    request, _, controls = w.runs[1]
    assert "personal answer" not in request.prompt and "biggest blocker" not in request.prompt
    assert "personal_tools" not in controls and not request.resume


def test_reactions_skip_personal_lookups_and_answers(w, service):
    Path("sandstorm.json").write_text(
        json.dumps(
            {
                "triggers": [
                    {
                        "name": "review",
                        "type": "reaction",
                        "emoji": "clipboard",
                        "prompt": "{{message.text}}",
                    }
                ]
            }
        )
    )
    for i, text in enumerate(
        ("<@UBOT|alias> My Gmail: private", "Private app result", "Ordinary")
    ):
        w.responses["reactions.get"] = {"message": message(text), "channel": "D1"}
        w.send(
            {
                "type": "reaction_added",
                "user": "U1",
                "reaction": "clipboard",
                "item": {"type": "message", "channel": "D1", "ts": "100.001"},
            },
            event_id=f"reaction-{i}",
        )
    assert len(w.runs) == 1 and "Ordinary" in w.runs[0][0].prompt


@pytest.mark.parametrize(
    "text",
    [
        "My question: how do I export a CSV?",
        "My goal: compare these two offers.",
        "My notes: draft an update",
    ],
)
def test_regular_prose_reaches_the_agent(w, text):
    w.send(message(text))
    assert text in w.runs[0][0].prompt


def test_stop_during_account_recheck_drops_result(w, service):
    reached = asyncio.Event()

    async def hold():
        reached.set()
        await asyncio.Event().wait()

    service.open.return_value.is_active.side_effect = hold
    w.events = [{**SUCCESS, "result": "personal answer"}]

    async def scenario():
        async with asyncio.timeout(2):
            task = asyncio.create_task(w.dispatch(message("My Gmail: review replies")))
            await reached.wait()
            await w.dispatch(
                {
                    "type": "agent_session_stopped",
                    "channel": "D1",
                    "user": "U1",
                    "thread_ts": "100.001",
                    "event_ts": "101.002",
                },
                event_id="stop",
            )
            await task

    asyncio.run(scenario())
    assert "personal answer" not in str(w.calls)
    assert w.store.get(w.runs[0][1]).error == "cancelled by user"


@pytest.mark.parametrize("condition", ["channel", "shared", "guest", "file", "empty", "unknown"])
def test_no_fallback_to_shared_credentials(w, service, condition):
    event = message("My Linear: find ticket", channel="C1" if condition == "channel" else "D1")
    if condition == "shared":
        event["is_ext_shared_channel"] = True
    if condition == "guest":
        w.responses["users.info"] = {"user": member(is_restricted=True)}
    if condition == "file":
        event["files"] = [{"id": "F1"}]
    if condition == "empty":
        event["text"] = "My Gmail:"
    if condition == "unknown":
        event["text"] = "My FakeApp: retrieve"
    w.send(event)
    assert not w.runs and not w.api("assistant.search.context")
    service.open.assert_not_awaited()
    if condition in ("shared", "channel"):
        assert not w.api("chat.postMessage") and w.api("chat.postEphemeral")[0]["user"] == "U1"


def test_disabled_and_disconnected_are_actionable(w, service, monkeypatch):
    monkeypatch.delenv("SANDSTORM_COMPOSIO_API_KEY")
    w.send(message("My Linear: private task"))
    assert "Composio" in w.api("chat.postMessage")[0]["text"]
    assert not w.runs
    monkeypatch.setenv("SANDSTORM_COMPOSIO_API_KEY", "host-only")
    service.open.side_effect = AppError("Connect this app first.")
    w.send(message("My Linear: private task"), event_id="Ev2")
    assert "/my-apps" in w.api("chat.postMessage")[-1]["text"]
    assert not w.runs and "private task" not in str(w.calls)


@pytest.mark.parametrize("failure", ["disconnect", "access", "error", "empty"])
def test_recheck_before_delivery_and_drop_all_intermediate_text(w, service, failure):
    w.events = [assistant("secret response"), {**SUCCESS, "result": "secret response"}]
    if failure == "disconnect":
        service.open.return_value.is_active.return_value = False
    if failure == "access":
        w.responses["users.info"] = lambda p: {
            "user": member(deleted=len(w.api("users.info")) > 1)
        }
    if failure == "error":
        w.events.append({"type": "error", "error": "secret details"})
    if failure == "empty":
        w.events = [SUCCESS]
    w.send(message("My Gmail: review replies"))
    assert len(w.runs) == 1 and "secret" not in str(w.calls)
    assert "/my-apps" in str(w.chunks())


@pytest.mark.parametrize("rule", ["*", "mcp__personal__*", "mcp__personal__LINEAR_SEARCH_ISSUES"])
def test_personal_calls_obey_approval_policy(w, service, rule, monkeypatch):
    w.app.sandstorm_routines.agent.approvals.rules = [rule]

    async def run(request, run_id, **controls):
        result = await controls["personal_tools"].execute("LINEAR_SEARCH_ISSUES", {"q": "review"})
        assert result == "private material"
        yield json.dumps({**SUCCESS, "result": "found"})

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)

    async def scenario():
        task = asyncio.create_task(w.dispatch(message("My Linear: search for review")))
        async with asyncio.timeout(2):
            while not w.api("chat.postEphemeral"):
                await asyncio.sleep(0)
            prompt = w.api("chat.postEphemeral")[0]
            assert prompt["channel"] == "D1" and prompt["user"] == "U1"
            yes = prompt["blocks"][2]["elements"][0]
            await action(w, yes, channel="D1", user="U2")
            service.open.return_value.execute.assert_not_awaited()
            await action(w, yes, channel="D1")
            await task
        service.open.return_value.execute.assert_awaited_once()

    asyncio.run(scenario())
