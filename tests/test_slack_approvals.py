"""Private, one-use decisions on individual tool calls."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from sandstorm import cancellation, slack_approvals


def test_approval_invalid_rules_do_not_enable_autonomous_mode(monkeypatch):
    for value in ("Bash,", "Bash*", "mcp__orders", "mcp__orders__po*", "mcp__orders__"):
        monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", value)
        with pytest.raises(ValueError, match="SANDSTORM_SLACK_APPROVAL_TOOLS"):
            slack_approvals.SlackApprovals()


def test_sensitive_oversized_timed_out_and_stopped_calls_are_declined(monkeypatch):
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "*")
    client = AsyncMock()
    desk = slack_approvals.SlackApprovals()

    async def ask(data):
        return await desk.request(
            "Bash",
            data,
            client=client,
            workspace="T1",
            channel="C1",
            thread_ts="1",
            user="U1",
            run_id="run",
        )

    async def run():
        cancellation.register_run("run")
        try:
            assert not await ask({"api_key": "do-not-show"})
            assert not await ask({"command": "x" * 2500})
            assert "do-not-show" not in str(client.mock_calls)
            assert "xxx" not in str(client.mock_calls)
            monkeypatch.setattr(slack_approvals, "_TIMEOUT", 0.01)
            assert not await ask({"command": "wait"})
            assert not desk.pending
            monkeypatch.setattr(slack_approvals, "_TIMEOUT", 90)
            task = asyncio.create_task(ask({"command": "test"}))
            await asyncio.sleep(0)
            assert desk.pending
            cancellation.request_cancellation("run")
            assert not await asyncio.wait_for(task, 1)
            assert not desk.pending
        finally:
            cancellation.unregister_run("run")

    asyncio.run(run())


def test_decision_is_consumed_once_from_the_expected_workspace(monkeypatch):
    monkeypatch.setenv("SANDSTORM_SLACK_APPROVAL_TOOLS", "mcp__crm__*,Write,Write")
    desk = slack_approvals.SlackApprovals()
    assert desk.rules == ["mcp__crm__*", "Write"]

    async def run():
        client = AsyncMock()
        client.agents_sessions_setStatus.side_effect = RuntimeError("Legacy session")
        cancellation.register_run("run")
        try:
            request = asyncio.create_task(
                desk.request(
                    "mcp__crm__send",
                    {"body": "Dear customer", "to": "the team"},
                    client=client,
                    workspace="T1",
                    channel="C1",
                    thread_ts="20.01",
                    user="U1",
                    run_id="run",
                )
            )
            await asyncio.sleep(0)
            sent = client.chat_postEphemeral.await_args.kwargs
            assert "thread_ts" not in sent
            assert sent["blocks"][1]["text"]["text"].startswith('"to": "the team"')
            button = sent["blocks"][2]["elements"][0]
            payload = {"actions": [button], "channel": {"id": "C1"}, "user": {"id": "U1"}}
            assert desk.resolve(payload, "T2") is None
            assert desk.resolve({**payload, "actions": []}, "T1") is None
            assert desk.resolve(payload, "T1") == "Approved once."
            assert desk.resolve(payload, "T1") is None
            assert await asyncio.wait_for(request, 1)
            assert not desk.pending
            assert [
                call.kwargs["status"] for call in client.agents_sessions_setStatus.await_args_list
            ] == ["suspended", "processing"]
        finally:
            cancellation.unregister_run("run")

    asyncio.run(run())
