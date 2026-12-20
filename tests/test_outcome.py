import json

import pytest

from sandstorm.outcome import RunOutcome
from sandstorm.store import RunStore


@pytest.mark.parametrize(
    "events, expected",
    [
        ([], "Agent stopped without a result"),
        ([{"type": "result", "subtype": "error_max_budget_usd"}], "error_max_budget_usd"),
        (
            [{"type": "result", "subtype": "success", "is_error": True, "result": "private"}],
            "Agent execution failed",
        ),
        (
            [
                {"type": "error", "error": "first failure"},
                {"type": "error", "error": "second failure"},
                {"type": "result", "is_error": True, "subtype": "error_during_execution"},
            ],
            "first failure",
        ),
        (
            [{"type": "error", "error": "timeout"}, {"type": "result", "subtype": "success"}],
            "timeout",
        ),
    ],
)
def test_failed_events_and_incomplete_streams_are_recorded(tmp_path, events, expected):
    store = RunStore(tmp_path / "runs.jsonl")
    store.create("id", "task", None)
    outcome = RunOutcome()
    for event in events:
        assert outcome.consume(json.dumps(event)) == event
    assert outcome.terminal_error == expected
    outcome.finish(store, "id", sandbox_id="sbx")
    run = store.get("id")
    assert run.status == "error" and run.error == expected
    assert run.sandbox_id is None


def test_legacy_cost_and_init_model_are_preserved_with_trailing_files(tmp_path):
    store = RunStore(tmp_path / "runs.jsonl")
    store.create("id", "task", None)
    outcome = RunOutcome()
    assert outcome.consume("malformed") == {}
    assert outcome.consume("[]") == {}
    outcome.consume('{"type":"system","subtype":"init","model":"sonnet","session_id":"sess"}')
    outcome.consume('{"type":"result","subtype":"end_turn","num_turns":3,"cost_usd":0.05}')
    outcome.consume('{"type":"file","name":"report.pdf"}')
    assert outcome.terminal_error is None
    outcome.finish(store, "id", sandbox_id="sbx")
    run = store.get("id")
    assert run.status == "completed" and run.error is None
    assert run.cost_usd == 0.05 and run.num_turns == 3 and run.model == "sonnet"
    assert run.agent_session_id == "sess" and run.sandbox_id == "sbx"
