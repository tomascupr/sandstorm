"""Exercise real Bolt routing, the Slack WebClient serializers and local run persistence."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402
from slack_sdk.web.async_client import AsyncWebClient  # noqa: E402
from slack_sdk.web.async_slack_response import AsyncSlackResponse  # noqa: E402

from sandstorm import cancellation, slack  # noqa: E402
from sandstorm.config import _build_agent_config  # noqa: E402
from sandstorm.store import RunStore  # noqa: E402


def message(text="Hello", *, channel="D1", ts="100.001", user="U1", **fields):
    dm = channel.startswith("D")
    return {
        "type": "message" if dm else "app_mention",
        "channel_type": "im" if dm else "channel",
        "channel": channel,
        "user": user,
        "ts": ts,
        "text": text,
        **fields,
    }


def envelope(event, *, event_id="Ev1", **fields):
    return {
        "type": "event_callback",
        "team_id": "T1",
        "api_app_id": "A1",
        "event_id": event_id,
        "event": event,
        **fields,
    }


def assistant(text):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def stream(kind, **fields):
    return {"type": "stream_event", "event": {"type": kind, **fields}}


def delta(text):
    return stream("content_block_delta", delta={"type": "text_delta", "text": text})


SUCCESS = {"type": "result", "subtype": "success", "num_turns": 2, "total_cost_usd": 0.02}


class Workspace:
    """Replace only the Slack and sandbox network boundaries."""

    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        self.calls = []
        self.runs = []
        self.responses = {
            "auth.test": {"user_id": "UBOT", "bot_id": "B1", "team_id": "T1"},
            "chat.startStream": {"ts": "105.005"},
        }
        self.events = [
            {"type": "system", "subtype": "init", "session_id": "session-1", "model": "sonnet"},
            assistant("Done"),
            SUCCESS,
        ]
        self.store = RunStore(tmp_path / "runs.jsonl")
        monkeypatch.setattr("sandstorm.store.run_store", self.store)
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "fake-secret")
        monkeypatch.setenv("SANDSTORM_SLACK_SEARCH", "1")
        monkeypatch.setenv("SANDSTORM_SLACK_BRAIN", "1")
        monkeypatch.setenv("SANDSTORM_BRAIN_DAILY_LIMIT", "0")
        monkeypatch.delenv("SANDSTORM_SLACK_APPROVAL_TOOLS", raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
        monkeypatch.setenv("E2B_API_KEY", "fake")
        monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", self.run)

        async def api_call(client, api_method, **kwargs):
            payload = kwargs.get("json") or kwargs.get("params") or kwargs.get("data") or {}
            self.calls.append((api_method, payload))
            response = self.responses.get(api_method, {})
            if callable(response):
                response = response(payload)
            if isinstance(response, Exception):
                raise response
            return AsyncSlackResponse(
                client=client,
                http_verb="POST",
                api_url=api_method,
                req_args={},
                data={"ok": True, **response},
                headers={},
                status_code=200,
            )

        monkeypatch.setattr(AsyncWebClient, "api_call", api_call)
        self.app = slack.create_slack_app(process_before_response=True)

    async def run(self, request, run_id, **kwargs):
        self.runs.append((request, run_id, kwargs))
        assert cancellation.is_registered(run_id)
        kwargs["sandbox_id_out"].append("sandbox-1")
        for event in self.events:
            yield json.dumps(event)

    async def dispatch(self, event, **options):
        request = AsyncBoltRequest(body=envelope(event, **options), mode="socket_mode")
        response = await self.app.async_dispatch(request)
        assert response.status == 200, response.body

    def send(self, event, **options):
        asyncio.run(self.dispatch(event, **options))

    def api(self, name):
        return [payload for method, payload in self.calls if method == name]

    def chunks(self):
        return [
            chunk
            for method, payload in self.calls
            if method.endswith("Stream")
            for chunk in (payload.get("chunks") or [])
        ]


@pytest.fixture
def workspace(monkeypatch, tmp_path):
    return Workspace(monkeypatch, tmp_path)


def test_top_level_dm_native_session_and_deduplication(workspace):
    w = workspace
    w.send(message())
    w.send(message())
    assert len(w.runs) == 1
    request, run_id, opts = w.runs[0]
    assert opts["keep_alive"] and opts["sandbox_id"] is None
    assert request.include_partial_messages
    assert request.user_id == "U1" and request.team_id == "T1"
    assert not cancellation.is_registered(run_id)
    assert w.api("agents.sessions.setStatus") == [
        {
            "channel_id": "D1",
            "thread_ts": "100.001",
            "status": "processing",
            "initiator_user_id": "U1",
            "title": "Hello",
        },
        {"channel_id": "D1", "thread_ts": "100.001", "status": "active"},
    ]
    assert w.api("chat.startStream")[0]["thread_ts"] == "100.001"
    assert w.api("chat.stopStream")[0]["blocks"][-1]["type"] == "context_actions"
    assert not w.api("conversations.replies")
    persisted = RunStore(w.store._path).get(run_id)
    assert persisted.sandbox_id == "sandbox-1"
    assert persisted.agent_session_id == "session-1"
    assert persisted.raw_prompt == "Hello"


@pytest.mark.parametrize(
    ("overlay", "expected"),
    [
        ({}, ["Read", "Write", "Skill"]),
        ({"model": "sonnet"}, ["Read", "Write", "Skill"]),
        ({"starter": "support-triage"}, ["Read"]),
        ({"allowed_tools": ["Write"]}, ["Write"]),
        ({"allowed_tools": []}, []),
    ],
)
def test_slack_keeps_project_skills_unless_channel_restricts_tools(
    workspace, monkeypatch, overlay, expected
):
    config = {
        "template_skills": True,
        "allowed_tools": ["Read", "Write"],
        "channels": {"C1": overlay},
    }
    monkeypatch.setattr("sandstorm.slack_context.load_sandstorm_config", lambda: config)
    workspace.send(message(channel="C1"))
    request, _, _ = workspace.runs[0]
    agent, _ = _build_agent_config(request, config, {})
    assert agent["allowed_tools"] == expected
    assert config["allowed_tools"] == ["Read", "Write"]


def test_long_thread_preserves_the_opener_and_complete_recent_replies(workspace):
    parent = message("Atlas launches Friday.", ts="90.001")
    event = message("Draft an update", ts="150.001", thread_ts=parent["ts"])
    replies = [message(f"Update {i} " + "x" * 1200, ts=f"{100 + i}.001") for i in range(44)]
    workspace.responses["conversations.replies"] = {"messages": [parent, *replies, event]}
    workspace.send(event)
    prompt = workspace.runs[0][0].prompt
    history = prompt.split("reference only):\n")[1].split("\n\nContext limits:")[0]
    assert len(history) <= 32_000
    assert history.startswith("[U1] Atlas launches Friday.\n")
    assert history.endswith(replies[-1]["text"])
    assert "Update 1 " not in history and prompt.count("Draft an update") == 1
    assert all(line.startswith("[U1] Update ") for line in history.splitlines()[1:])
    assert prompt.count("selection of replies") == 1
    assert "selection of replies" in str(workspace.calls) and "39 replies" not in str(
        workspace.calls
    )


def test_channel_preserves_teammates_and_current_prompt_once(workspace):
    w = workspace
    event = message("<@UBOT> draft for <@U2>", channel="C1", thread_ts="90.001")
    w.responses["conversations.replies"] = {
        "messages": [{"user": "U2", "text": "Earlier context", "ts": "90.001"}, event]
    }
    w.send(event)
    request, _, _ = w.runs[0]
    assert request.prompt.count("draft for <@U2>") == 1
    assert "<@UBOT>" not in request.prompt
    assert "Earlier context" in request.prompt
    assert "Earlier context" not in w.store._path.read_text()
    assert request._memories == ()
    payload = w.api("chat.startStream")[0]
    assert payload["recipient_team_id"] == "T1"
    assert payload["recipient_user_id"] == "U1"
    assert payload["thread_ts"] == "90.001"


def test_complete_sdk_messages_report_real_usage_and_task_state(workspace):
    w = workspace
    tool = {"type": "tool_use", "id": "T1", "name": "Bash"}
    w.events = [
        {"type": "system", "subtype": "init", "model": "actual-model"},
        assistant("First response"),
        {"type": "assistant", "message": {"content": [tool]}},
        assistant("Second response"),
        {**SUCCESS, "subtype": "end_turn"},
    ]
    w.send(message())
    chunks = w.chunks()
    assert [c["text"] for c in chunks if c["type"] == "markdown_text"] == [
        "First response",
        "\n\nSecond response",
    ]
    assert {
        "type": "task_update",
        "id": "T1",
        "title": "Run a command",
        "status": "in_progress",
    } in chunks
    assert "actual-model" in str(w.api("chat.stopStream"))
    run = RunStore(w.store._path).get(w.runs[0][1])
    assert (run.status, run.model, run.num_turns, run.cost_usd) == (
        "completed",
        "actual-model",
        2,
        0.02,
    )


def test_streaming_text_tasks_and_private_events(workspace):
    w = workspace
    w.events = [
        stream("content_block_start", content_block={"type": "text", "text": ""}),
        delta("Ahoj "),
        delta("🌊"),
        assistant("Ahoj 🌊"),
        stream("content_block_stop"),
        stream("content_block_delta", delta={"type": "thinking_delta", "thinking": "private"}),
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "read",
                        "name": "Read",
                        "input": {"path": "private"},
                    },
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "read", "content": "private"},
                ]
            },
        },
        {**assistant("private"), "parent_tool_use_id": "sub"},
        assistant("Final answer"),
        {**SUCCESS, "result": "Final answer"},
    ]
    w.send(message())
    chunks = w.chunks()
    assert [c["text"] for c in chunks if c["type"] == "markdown_text"] == [
        "Ahoj 🌊",
        "\n\nFinal answer",
    ]
    tasks = [c for c in chunks if c["type"] == "task_update"]
    assert [t["status"] for t in tasks] == ["in_progress", "complete"]
    assert tasks[0]["id"] == tasks[1]["id"] == "read"
    assert "private" not in str(w.calls)


def test_concurrent_followup_uses_new_session(workspace, monkeypatch):
    w = workspace
    started, release = asyncio.Event(), asyncio.Event()

    async def run(request, run_id, **kwargs):
        if not started.is_set():
            started.set()
            await release.wait()
        async for line in w.run(request, run_id, **kwargs):
            yield line

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)

    async def send():
        first = asyncio.create_task(w.dispatch(message()))
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(
            w.dispatch(message("Follow-up", ts="101.123", thread_ts="100.001"), event_id="Ev2")
        )
        await asyncio.sleep(0)
        assert not w.api("conversations.replies")
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(send())
    assert len(w.runs) == 2
    assert w.runs[1][0].resume == "session-1"
    assert w.runs[1][2]["sandbox_id"] == "sandbox-1"


def test_stop_for_a_finished_stream_cannot_cancel_its_follow_up(workspace, monkeypatch):
    preparing = asyncio.Event()
    run_ids = []

    async def run(request, run_id, **kwargs):
        run_ids.append(run_id)
        preparing.set()
        await cancellation.cancellation_event(run_id).wait()
        yield json.dumps({"type": "error", "error": "cancelled by user"})

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)
    reply = message(channel="C1", thread_ts="100.001", ts="105.123")
    stop = {
        "type": "agent_session_stopped",
        "user": "U2",
        "channel": "C1",
        "thread_ts": "100.001",
        "event_ts": "106.001",
    }

    async def send():
        async with asyncio.timeout(2):
            task = asyncio.create_task(workspace.dispatch(reply))
            await preparing.wait()
            await workspace.dispatch({**stop, "streaming_message_ts": ["105.005"]}, event_id="Ev2")
            assert not cancellation.is_cancelled(run_ids[0])
            await workspace.dispatch({**stop, "streaming_message_ts": []}, event_id="Ev3")
            await task

    asyncio.run(send())
    assert "<@U2>" in workspace.api("chat.postMessage")[0]["text"]


def test_native_stop_is_thread_scoped_and_cancels_once(workspace, monkeypatch):
    w = workspace
    started = asyncio.Event()
    run_ids = []

    async def run(request, run_id, **kwargs):
        run_ids.append(run_id)
        yield json.dumps(assistant("Started"))
        started.set()
        await asyncio.wait_for(cancellation.cancellation_event(run_id).wait(), 2)
        yield json.dumps({"type": "error", "error": "cancelled by user"})

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)
    stop = {
        "type": "agent_session_stopped",
        "user": "U2",
        "channel": "C1",
        "thread_ts": "100.001",
        "streaming_message_ts": ["105.005"],
        "event_ts": "106.0",
    }

    async def send():
        task = asyncio.create_task(w.dispatch(message(channel="C1")))
        await asyncio.wait_for(started.wait(), timeout=2)
        await w.dispatch({**stop, "channel": "C2"}, event_id="Ev2")
        await w.dispatch({**stop, "streaming_message_ts": ["95.005"]}, event_id="Ev3")
        await w.dispatch({**stop, "event_ts": "099.001"}, event_id="Ev4")
        assert not cancellation.is_cancelled(run_ids[0])
        await w.dispatch(stop, event_id="Ev5")
        await task

    asyncio.run(send())
    assert len(run_ids) == 1
    assert w.store.get(run_ids[0]).status == "error"
    assert not cancellation.is_registered(run_ids[0])
    assert w.api("agents.sessions.setStatus")[-1]["status"] == "active"
    assert "<@U2>" in w.api("chat.postMessage")[0]["text"]
    assert not w.api("chat.stopStream")


@pytest.mark.parametrize(
    "event",
    [
        message(user="UBOT"),
        message(bot_id="B5"),
        message(subtype="message_changed"),
        message(subtype="message_deleted"),
        {**message(channel="C7"), "type": "message"},
    ],
)
def test_unaddressed_events_do_not_start_runs(workspace, event):
    workspace.send(event)
    assert not workspace.runs


def test_file_only_and_shared_channel_memory(workspace, monkeypatch):
    download = AsyncMock(return_value=({}, {"report.pdf": b"pdf"}))
    monkeypatch.setattr("sandstorm.slack_context._download_thread_files", download)
    workspace.send(
        message("", channel="C2", files=[{"id": "F1"}], subtype="file_share"),
        is_ext_shared_channel=True,
    )
    request, run_id, kwargs = workspace.runs[0]
    assert request._memories == ()
    assert "report.pdf" in request.prompt
    assert kwargs["binary_files"] == {"report.pdf": b"pdf"}
    assert workspace.store.get(run_id).files_count == 1


def test_message_prompts_and_home_are_separate(workspace):
    w = workspace
    event = {"type": "app_home_opened", "user": "U1", "channel": "D1", "tab": "messages"}
    w.send(event)
    assert not w.api("views.publish")
    prompts = w.api("assistant.threads.setSuggestedPrompts")[0]
    assert "thread_ts" not in prompts
    assert 1 <= len(prompts["prompts"]) <= 4
    w.send({**event, "tab": "home"}, event_id="Ev2")
    assert w.api("views.publish")[0]["user_id"] == "U1"


def test_suggest_search_only_for_the_channel_open_right_now(workspace, monkeypatch):
    w = workspace
    event = {"type": "app_home_opened", "user": "U1", "channel": "D1", "tab": "messages"}
    entity = {"type": "slack#/types/channel_id", "value": "C123"}
    info = {
        "id": "C123",
        "is_channel": True,
        "is_member": True,
        "is_private": False,
        "is_archived": False,
        "is_shared": False,
        "context_team_id": "T1",
    }
    w.responses["conversations.info"] = {"channel": info}
    w.send({**event, "context": {"entities": [entity]}})
    w.send(event, event_id="Ev2")
    for flag in ("is_private", "is_shared"):
        w.responses["conversations.info"] = {"channel": {**info, flag: True}}
        w.send({**event, "context": {"entities": [entity]}}, event_id=flag)
    monkeypatch.setenv("SANDSTORM_SLACK_SEARCH", "0")
    w.send(event, event_id="Ev3")
    channel, generic, private, shared, disabled = w.api("assistant.threads.setSuggestedPrompts")
    assert private == shared == generic
    assert len(channel["prompts"]) == 4
    assert "in:<#C123>" in channel["prompts"][0]["message"]
    assert generic["prompts"][0]["title"] == "Search Slack" and "C123" not in str(generic)
    assert disabled["prompts"] == channel["prompts"][1:]


def test_stale_installation_with_static_prompts_does_not_break_messages(workspace, caplog):
    workspace.responses["assistant.threads.setSuggestedPrompts"] = RuntimeError("unsupported")
    workspace.send({"type": "app_home_opened", "user": "U1", "channel": "D1", "tab": "messages"})
    assert "Could not set Slack suggestions" in caplog.text
    assert not workspace.api("chat.postMessage")


def test_broken_stream_falls_back_without_rerunning(workspace):
    w = workspace
    w.responses["chat.startStream"] = RuntimeError("no streaming")
    w.send(message())
    assert len(w.runs) == 1
    assert w.api("chat.postMessage")[0]["text"] == "Done"
    assert w.store.list()[0]["status"] == "completed"


@pytest.mark.parametrize("text_size", [0, 12_300])
def test_first_event_is_a_tool_and_its_status_survives_stream_rotation(workspace, text_size):
    def event(role, content):
        return {"type": role, "message": {"content": [content]}}

    workspace.events = [
        event("assistant", {"type": "tool_use", "name": "Read", "id": "T1"}),
        assistant("x" * text_size),
        event("user", {"type": "tool_result", "tool_use_id": "T1", "is_error": True}),
        assistant("Please attach a new file."),
        SUCCESS,
    ]
    workspace.send(message())
    tasks = [c for c in workspace.chunks() if c["type"] == "task_update"]
    assert [(t["id"], t["status"]) for t in tasks] == [("T1", "in_progress"), ("T1", "error")]
    assert len(workspace.api("chat.startStream")) == (2 if text_size else 1)


def test_rotate_stream_and_keep_all_text(workspace):
    w = workspace
    text = "a" * 12_300
    w.events = [assistant(text), SUCCESS]
    w.send(message())
    assert len(w.api("chat.startStream")) == 2
    assert w.api("chat.stopStream")[0]["session_status"] == "processing"
    assert "".join(c["text"] for c in w.chunks()) == text
    assert all(len(c["text"]) <= 12_000 for c in w.chunks())


def test_error_on_reused_sandbox_never_replays_or_leaks(workspace):
    w = workspace
    w.send(message())
    w.events = [{"type": "error", "error": "secret provider detail"}]
    w.send(message("More", ts="109.123", thread_ts="100.001"), event_id="Ev2")
    assert len(w.runs) == 2
    assert w.runs[-1][2]["sandbox_id"] == "sandbox-1"
    failed = w.store.list()[0]
    assert failed["status"] == "error" and failed["error"] == "Agent execution failed"
    assert "secret provider detail" not in str(w.calls) + w.store._path.read_text()
    assert failed["id"] in str(w.chunks()) and "before retrying" in str(w.chunks())
    assert w.api("agents.sessions.setStatus")[-1]["status"] == "active"


def test_signed_http_retries_ack_before_the_sandbox_finishes(workspace, monkeypatch):
    import time

    import httpx
    from fastapi import FastAPI
    from slack_sdk.signature import SignatureVerifier

    from sandstorm import slack_routes

    server = FastAPI()
    server.include_router(slack_routes.router)
    monkeypatch.setattr(slack_routes, "_handler", None)
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(request, run_id, **kwargs):
        started.set()
        await release.wait()
        async for line in workspace.run(request, run_id, **kwargs):
            yield line

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", hold)

    async def send():
        data = json.dumps(envelope(message("Signed request")))
        ts = str(int(time.time()))
        signature = SignatureVerifier(signing_secret="fake-secret").generate_signature(
            timestamp=ts, body=data
        )
        headers = {
            "content-type": "application/json",
            "x-slack-request-timestamp": ts,
            "x-slack-signature": signature,
            "x-slack-retry-num": "1",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="http://test"
        ) as client:
            invalid = await client.post("/slack/events", content=data + " ", headers=headers)
            assert invalid.status_code == 401
            async with asyncio.timeout(2):
                response = await client.post("/slack/events", content=data, headers=headers)
                await started.wait()
                assert response.status_code == 200
                duplicate = await client.post("/slack/events", content=data, headers=headers)
                assert duplicate.status_code == 200
                assert not workspace.runs
                release.set()
                while not workspace.api("chat.stopStream"):
                    await asyncio.sleep(0)
            assert len(workspace.runs) == 1

    asyncio.run(send())


def test_socket_mode_works_without_http_signing_secret(workspace, monkeypatch):
    monkeypatch.delenv("SLACK_SIGNING_SECRET")
    workspace.app = slack.create_slack_app(process_before_response=True)
    workspace.send(message())
    assert len(workspace.runs) == 1


async def action(w, button, *, user="U1", team="T1", channel="C1", thread="100.001"):
    body = {
        "type": "block_actions",
        "api_app_id": "A1",
        "team": {"id": team},
        "user": {"id": user, "team_id": team},
        "channel": {"id": channel},
        "message": {"thread_ts": thread},
        "actions": [button],
    }
    res = await w.app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))
    assert res.status == 200


@pytest.mark.parametrize("approve", [True, False])
def test_one_tool_approval_is_private_and_bound_to_requester(workspace, monkeypatch, approve):
    w = workspace
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "Bash,mcp__sales__*")
    w.app = slack.create_slack_app(process_before_response=True)
    result = []

    async def run(request, run_id, **kwargs):
        assert kwargs["approval_tools"] == ["Bash", "mcp__sales__*"]
        result.append(await kwargs["approve_tool"]("Bash", {"command": "echo preview"}))
        async for line in w.run(request, run_id, **kwargs):
            yield line

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)

    async def send():
        task = asyncio.create_task(w.dispatch(message("Use a tool", channel="C1")))
        async with asyncio.timeout(2):
            while not w.api("chat.postEphemeral"):
                await asyncio.sleep(0)
            prompt = w.api("chat.postEphemeral")[0]
            assert prompt["channel"] == "C1" and prompt["user"] == "U1"
            assert prompt["blocks"][1]["text"]["type"] == "plain_text"
            assert "echo preview" in prompt["blocks"][1]["text"]["text"]
            yes, no = prompt["blocks"][2]["elements"]
            assert "preview" not in str(yes)
            await action(w, yes, user="U9")
            await action(w, yes, channel="C9")
            await action(w, yes, thread="90.000")
            assert not result
            await action(w, yes if approve else no)
            await action(w, no if approve else yes)
            await task
            await action(w, yes)
        assert result == [approve]
        assert "preview" not in str(w.chunks())

    asyncio.run(send())


def test_approval_session_suspends_and_continues_after_decision(workspace, monkeypatch):
    w = workspace
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "Write")
    w.app = slack.create_slack_app(process_before_response=True)

    async def run(request, run_id, **kwargs):
        decision = asyncio.create_task(kwargs["approve_tool"]("Write", {"file_path": "plan.md"}))
        async with asyncio.timeout(2):
            while not w.api("chat.postEphemeral"):
                await asyncio.sleep(0)
            sent = w.api("chat.postEphemeral")[0]
            await action(w, sent["blocks"][-1]["elements"][1], channel="D1")
            assert not await decision
        yield json.dumps({**SUCCESS, "result": "Declined."})

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)
    w.send(message("Draft a plan file"))
    assert [s["status"] for s in w.api("agents.sessions.setStatus")] == [
        "processing",
        "suspended",
        "processing",
        "active",
    ]


def test_native_feedback_does_not_replace_the_answer(workspace):
    w = workspace
    w.send(message(channel="C1"))
    run = w.store.get(w.runs[0][1])
    element = w.api("chat.stopStream")[0]["blocks"][-1]["elements"][0]
    button = {"action_id": element["action_id"], "value": element["positive_button"]["value"]}
    asyncio.run(action(w, button, thread="other"))
    assert not run.feedback
    asyncio.run(action(w, button, user="U2"))
    assert (run.feedback, run.feedback_user) == ("positive", "U2")
    assert w.api("chat.postEphemeral")[0]["user"] == "U2"
    assert not w.api("chat.update")


def test_failed_append_only_falls_back_with_unacknowledged_text(workspace):
    w = workspace
    w.events = [assistant("First"), assistant("Second"), SUCCESS]
    w.responses["chat.appendStream"] = RuntimeError("no longer available")
    w.send(message())
    [fallback] = w.api("chat.postMessage")
    assert fallback["text"].strip() == "Second"
    assert "First" not in fallback["text"]
    assert not w.api("chat.stopStream")[0].get("markdown_text")
    assert len(w.runs) == 1


def test_sensitive_prompt_omitted_from_sidebar(workspace):
    workspace.send(message("API key: example"))
    assert workspace.api("agents.sessions.setStatus")[0]["title"] == "Sandstorm"
    record = workspace.store.get(workspace.runs[0][1])
    assert not record.raw_prompt and "example" not in record.prompt
