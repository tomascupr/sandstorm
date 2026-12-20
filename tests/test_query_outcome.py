"""An apparent success must not hide a later transport or cleanup failure."""

import json
import logging

import pytest
from click.testing import CliRunner

from sandstorm import cancellation, main
from sandstorm.cli import cli
from sandstorm.store import RunStore


async def truncated(*args, **kwargs):
    yield '{"type":"result","subtype":"success","num_turns":1}'
    # A missing E2B command end event can raise an untyped exception.
    raise Exception("sensitive transport details")


@pytest.mark.parametrize("finish", ["truncated", "missing", "agent", "cancelled", "success"])
def test_query_records_terminal_outcome(client_no_auth, tmp_path, monkeypatch, caplog, finish):
    store = RunStore(tmp_path / "runs.jsonl")
    monkeypatch.setattr(main, "run_store", store)

    async def stream(request, run_id):
        assert request.include_partial_messages
        assert cancellation.is_registered(run_id)
        if finish == "truncated":
            async for line in truncated():
                yield line
        elif finish == "agent":
            yield '{"type":"result","is_error":true,"subtype":"success"}'
        elif finish == "cancelled":
            yield '{"type":"error","error":"cancelled by user"}'
            raise Exception("subsequent teardown")
        elif finish == "success":
            yield '{"type":"result","total_cost_usd":0.01}'
            yield '{"type":"file","name":"result.txt"}'

    monkeypatch.setattr(main, "run_agent_in_sandbox", stream)
    with caplog.at_level(logging.INFO):
        response = client_no_auth.post(
            "/query",
            json={
                "prompt": "private request",
                "include_partial_messages": True,
                "channel_id": "C1",
            },
        )
    assert response.status_code == 200
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]
    [run] = RunStore(store._path).list()
    assert run["channel_id"] == "C1"
    assert not cancellation.is_registered(run["id"])
    assert "private request" not in caplog.text
    assert "sensitive transport" not in caplog.text + response.text + str(run)
    assert run["status"] == ("completed" if finish == "success" else "error")
    if finish == "success":
        assert events[-1]["type"] == "file"
    elif finish == "agent":
        assert len(events) == 1 and run["error"] == "Agent execution failed"
    else:
        errors = [event for event in events if event["type"] == "error"]
        assert len(errors) == 1 and errors[0]["error"] == run["error"]


def test_cli_exits_on_late_untyped_error(monkeypatch, test_env_no_auth):
    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", truncated)
    result = CliRunner().invoke(cli, ["run", "do something"])
    assert result.exit_code == 1
    assert "Agent execution interrupted" in result.output
    assert "sensitive transport" not in result.output


@pytest.mark.parametrize("cost", [0.0, 0.55])
def test_failed_run_keeps_reported_usage_without_resume_ids(
    client_no_auth, tmp_path, monkeypatch, cost
):
    store = RunStore(tmp_path / "runs.jsonl")
    monkeypatch.setattr(main, "run_store", store)

    async def stream(request, run_id):
        yield '{"type":"system","subtype":"init","model":"sonnet","session_id":"sess"}'
        yield json.dumps(
            {
                "type": "result",
                "subtype": "error_max_turns",
                "num_turns": 4,
                "total_cost_usd": cost,
            }
        )

    monkeypatch.setattr(main, "run_agent_in_sandbox", stream)
    response = client_no_auth.post("/query", json={"prompt": "draft a plan"})
    assert response.status_code == 200
    [summary] = client_no_auth.get("/runs?view=summary").json()
    [saved] = RunStore(store._path).list()
    for row in (summary, saved):
        assert row["status"] == "error" and row["error"] == "error_max_turns"
        assert row["cost_usd"] == cost and row["num_turns"] == 4
        assert row["model"] == "sonnet"
    assert saved["agent_session_id"] is None and saved["sandbox_id"] is None
