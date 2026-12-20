"""Run the scheduler against Bolt with only Slack and the sandbox replaced."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("slack_bolt")
from sandstorm import slack_routes  # noqa: E402
from sandstorm.routines import Routine  # noqa: E402
from sandstorm.slack_routines import running_routines  # noqa: E402
from tests.slack_workspace import SUCCESS, action, member, message, public  # noqa: E402
from tests.slack_workspace import knowledge_workspace as knowledge_workspace


@pytest.fixture
def worker(w):
    w.responses["chat.postMessage"] = lambda p: {
        "channel": "D1" if p["channel"] == "U1" else p["channel"],
        "ts": "111.200",
    }
    w.responses["conversations.members"] = {"members": ["U1"]}
    return w.app.sandstorm_routines


DUE = Routine("r", "T1", "U1", "", "", "Review prices", "UTC", 1)


@pytest.mark.parametrize(
    "text",
    [
        "Schedule every Monday at noon order coffee",
        "Remind me tomorrow to review budget",
        "Follow up next week about outstanding invoices",
        "Every Monday at noon order supplies",
        "Every Monday morning review the invoices",
        "Schedule remind me tomorrow at noon to check outstanding orders",
        "Remind me to submit an invoice in 30 minutes",
    ],
)
def test_unsupported_time_never_starts_an_immediate_run(w, text):
    w.send(message(text))
    assert not w.runs and "Start with a time" in w.api("chat.postMessage")[0]["text"]


def test_uninstall_expires_outstanding_previews(w, worker):
    w.send(message("Remind me in 5 minutes to check prices"))
    button = w.api("chat.postMessage")[0]["blocks"][-1]["elements"][0]
    w.send({"type": "app_uninstalled"}, event_id="Ev2")
    asyncio.run(action(w, button, channel="D1"))
    assert not worker.store.list("T1", "U1")


def test_recheck_membership_when_queued_work_begins(w, worker):
    worker.store.add(replace(DUE, channel="C1"))
    membership = iter([["U1"], []])
    w.responses["conversations.members"] = lambda _: {"members": next(membership)}
    asyncio.run(poll(worker))
    assert not w.runs and worker.store.get("T1", "U1", "r").state == "paused"


@pytest.mark.parametrize("files", [[], [{"type": "file", "name": "table.csv", "data": "YQ=="}]])
def test_empty_or_failed_delivery_pauses_scheduled_task(w, worker, monkeypatch, files):
    async def fail(**_):
        raise RuntimeError("no upload")

    monkeypatch.setattr(worker.client, "files_upload_v2", fail)
    worker.store.add(DUE)
    w.events = [*files, SUCCESS]
    asyncio.run(poll(worker))
    assert worker.store.get("T1", "U1", "r").last_status == "failed"


async def poll(worker):
    await worker.tick()
    await asyncio.gather(*worker.active.values())


def test_private_reminder_from_preview_to_delivery_and_no_replay(w, worker):
    async def scenario():
        await w.dispatch(message("Remind me in 5 minutes to check <@U2>"))
        button = w.api("chat.postMessage")[0]["blocks"][-1]["elements"][0]
        await action(w, button, channel="D1")
        [r] = worker.store.list("T1", "U1")
        assert worker.store.change(r, "run", now=1)
        await poll(worker)
        await poll(worker)

    asyncio.run(scenario())
    preview, delivered = w.api("chat.postMessage")
    assert delivered["channel"] == "U1" and delivered["mrkdwn"] is False
    assert delivered["blocks"][0]["text"] == {
        "type": "plain_text",
        "text": "Reminder · check <@U2>",
    }
    assert worker.store.list("T1", "U1")[0].state == "done"
    assert not w.runs


def test_scheduled_agent_uses_destination_defaults_and_fresh_session(w, worker, monkeypatch):
    Path("sandstorm.json").write_text(
        json.dumps(
            {
                "allowed_tools": ["WebSearch", "Read", "Write"],
                "channels": {"C1": {"allowed_tools": ["Read", "WebFetch"]}},
            }
        )
    )
    w.responses["conversations.members"] = lambda p: (
        {"members": ["U1"]} if p.get("cursor") else {"response_metadata": {"next_cursor": "more"}}
    )
    w.responses["conversations.replies"] = {
        "messages": [message("Market report", ts="99.001", files=[{"id": "F1"}])]
    }
    r = replace(DUE, channel="C1", thread_ts="99.001", repeat="Every day at 09:00")
    assert worker.store.add(r)
    asyncio.run(poll(worker))
    assert len(w.api("conversations.members")) == 4
    assert w.api("chat.postMessage")[0]["thread_ts"] == r.thread_ts
    request, run_id, controls = w.runs[0]
    assert request.allowed_tools == ["WebFetch"]
    assert request.channel_id == "C1" and request._memories == ()
    assert "Market report" in request.prompt and not request.files and not controls["binary_files"]
    assert not controls["keep_alive"] and not controls["sandbox_id"]
    assert not w.store.get(run_id).sandbox_id and not request.resume
    assert not w.api("assistant.search.context") and not w.api("files.info")
    [next_run] = worker.store.list("T1", "U1")
    assert next_run.state == "active" and next_run.next_at > 1

    monkeypatch.setenv("SANDSTORM_ROUTINE_TOOLS", "Read,Write")
    assert worker.store.change(next_run, "run", now=1)
    asyncio.run(poll(worker))
    assert w.runs[-1][0].allowed_tools == ["Read"]


@pytest.mark.parametrize("tools", [None, [], ["Read"], ["Read", "WebSearch"]])
def test_scheduled_defaults_never_expand_project_tools(w, worker, tools):
    if tools is not None:
        Path("sandstorm.json").write_text(json.dumps({"allowed_tools": tools}))
    worker.store.add(DUE)
    asyncio.run(poll(worker))
    request, _, _ = w.runs[0]
    assert request.allowed_tools == [
        t for t in ("WebSearch", "WebFetch") if tools is None or t in tools
    ]
    assert w.api("chat.startStream")[0]["channel"] == "D1"
    assert not w.api("conversations.replies")


@pytest.mark.parametrize(
    "method, response",
    [
        ("conversations.info", {"channel": public(is_shared=True)}),
        ("conversations.info", {"channel": public(is_member=False)}),
        ("conversations.members", {"members": ["U2"]}),
        ("conversations.members", {"response_metadata": {"next_cursor": "cycle"}}),
        ("users.info", {"user": member(deleted=True)}),
        ("users.info", {"user": member(team_id="T2")}),
        ("users.info", TimeoutError()),
    ],
)
def test_revoked_access_pauses_before_channel_or_agent(w, worker, method, response):
    w.responses[method] = response
    worker.store.add(replace(DUE, channel="C1"))
    asyncio.run(poll(worker))
    assert not w.runs
    assert worker.store.get("T1", "U1", "r").last_status == "access"
    assert all(
        p["channel"] == "U1" and "prices" not in p["text"] for p in w.api("chat.postMessage")
    )


def test_worker_binds_workspace_recovers_once_and_does_not_repeat_failures(w, worker):
    asyncio.run(poll(worker))
    assert not w.api("auth.test")
    worker.store.add(replace(DUE, team="T2", id="other"))
    worker.store.add(replace(DUE, id="crash"))
    worker.store.claim(replace(DUE, id="crash"), now=5)
    worker.store.add(DUE)
    w.events = [{"type": "error", "error": "private text"}]
    asyncio.run(poll(worker))
    asyncio.run(poll(worker))
    assert worker.store.get("T1", "U1", "crash").last_status == "interrupted"
    assert worker.store.get("T1", "U1", "r").last_status == "failed"
    assert worker.store.get("T2", "U1", "other").state == "active"
    assert len(w.api("auth.test")) == len(w.runs) == 1
    assert "private text" not in str(w.calls)


def test_wrong_dm_never_receives_agent_response(w, worker):
    worker.store.add(DUE)
    w.responses["chat.postMessage"] = {"channel": "C1", "ts": "111.200"}
    asyncio.run(poll(worker))
    assert not w.runs and worker.store.get("T1", "U1", "r").last_status == "delivery"


def test_channel_and_installation_removal(w, worker):
    worker.store.add(DUE)
    worker.store.add(replace(DUE, id="two", channel="C1"))
    w.send({"type": "channel_shared", "channel": "C1"})
    assert worker.store.list("T1", "U1") == [DUE]
    w.send({"type": "app_uninstalled"}, event_id="Ev2")
    assert not worker.store.list("T1", "U1")


def test_scheduled_tools_still_require_the_owners_approval(w, worker, monkeypatch):
    worker.agent.approvals.rules = ["WebSearch"]
    worker.store.add(DUE)
    decisions = []

    async def run(request, run_id, **kwargs):
        assert kwargs["approval_tools"] == ["WebSearch"]
        decisions.append(await kwargs["approve_tool"]("WebSearch", {"query": "models"}))
        async for line in w.run(request, run_id, **kwargs):
            yield line

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", run)

    async def scenario():
        task = asyncio.create_task(poll(worker))
        async with asyncio.timeout(2):
            while not w.api("chat.postEphemeral"):
                await asyncio.sleep(0)
            prompt = w.api("chat.postEphemeral")[0]
            assert prompt["channel"] == "D1" and prompt["user"] == "U1"
            yes = prompt["blocks"][2]["elements"][0]
            await action(w, yes, channel="D1", thread="111.200", user="U2")
            assert not decisions
            await action(w, yes, channel="D1", thread="111.200")
            await task

    asyncio.run(scenario())
    assert decisions == [True]


@pytest.mark.parametrize("fastapi", [False, True])
def test_shutdown_stops_inflight_work(w, worker, monkeypatch, fastapi):
    worker.store.add(DUE)
    monkeypatch.setattr(slack_routes, "_handler", SimpleNamespace(app=w.app))
    started = asyncio.Event()

    async def wait(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(worker.agent, "turn", wait)

    async def scenario():
        async with slack_routes.slack_background() if fastapi else running_routines(w.app):
            await asyncio.wait_for(started.wait(), 2)

    asyncio.run(scenario())
    assert not worker.active
    assert worker.store.get("T1", "U1", "r").last_status == "interrupted"
