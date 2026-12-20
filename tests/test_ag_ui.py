"""AG-UI 1.0 through FastAPI and the actual SSE and AG-UI decoders, with no paid calls."""

import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx_sse import EventSource
from pydantic import TypeAdapter

pytest.importorskip("ag_ui")
from ag_ui.core import Event  # noqa: E402

from sandstorm import ag_ui, auth, cancellation  # noqa: E402

_EVENT = TypeAdapter(Event)
_PATH = "/ag-ui"


def _input(text="Draft an update", **fields):
    return {
        "threadId": "thread1",
        "runId": "run1",
        "messages": [{"role": "user", "id": "u1", "content": text}],
        **fields,
    }


def _decode(response):
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store"
    return [
        _EVENT.validate_json(event.data).model_dump(by_alias=True, mode="json")
        for event in EventSource(response).iter_sse()
    ]


def _delta(text):
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        },
    }


@pytest.fixture
def calls(monkeypatch):
    calls = []

    async def sandbox(query, request_id, **kwargs):
        calls.append((query, request_id, kwargs))
        assert cancellation.is_registered(request_id)
        for event in [
            {"type": "system", "session_id": "private SDK id"},
            {"type": "stderr", "data": "private stderr"},
            {"type": "file", "name": "private file"},
            {**_delta("private subagent"), "parent_tool_use_id": "tool-id"},
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "thinking_delta", "thinking": "private thinking"},
                },
            },
            _delta("Ahoj "),
            _delta("🌍"),
            {"type": "result", "subtype": "success", "result": "Ahoj 🌍"},
        ]:
            yield json.dumps(event)

    monkeypatch.setattr(ag_ui, "run_agent_in_sandbox", sandbox)
    return calls


@pytest.fixture
def local_app(test_env, monkeypatch, calls):
    monkeypatch.setattr(auth, "_valid_keys", [])
    monkeypatch.setattr(auth, "_auth_enabled", False)
    auth.load_api_keys()
    app = FastAPI()
    app.include_router(ag_ui.router)
    return app


@pytest.fixture
def api(local_app, valid_token):
    with TestClient(local_app, headers={"Authorization": f"Bearer {valid_token}"}) as client:
        yield client


def test_main_mount_and_rotated_auth(client_with_rotation, previous_token, calls):
    response = client_with_rotation.post(
        _PATH, headers={"Authorization": f"Bearer {previous_token}"}, json=_input()
    )
    assert _decode(response)[-1]["type"] == "RUN_FINISHED"
    assert len(calls) == 1


def test_requires_authentication_before_reading_input(local_app, monkeypatch, calls):
    with TestClient(local_app) as client:
        assert client.post(_PATH, content=b"malformed").status_code == 401
        bad_key = {"Authorization": "Bearer wrong-key"}
        assert client.post(_PATH, headers=bad_key, json=_input()).status_code == 401
        monkeypatch.delenv("SANDSTORM_API_KEY")
        auth.load_api_keys()
        assert client.post(_PATH, headers=bad_key, json=_input()).status_code == 503
    assert not calls


def test_typed_text_stream_restricts_input_and_output(api, calls):
    payload = _input(
        messages=[
            {"role": "system", "id": "s1", "content": "private system"},
            {"role": "user", "id": "u1", "content": "First turn"},
            {"role": "assistant", "id": "a1", "content": "Previous answer"},
            {"role": "tool", "id": "t1", "toolCallId": "tool", "content": "private tool"},
            {
                "role": "user",
                "id": "u2",
                "content": [{"type": "text", "text": "Finish"}, {"type": "text", "text": "it"}],
            },
        ],
        state={"allowed_tools": ["Bash"], "team_id": "private workspace"},
        forwardedProps={"openbotRun": "private token", "model": "private model"},
        tools=[{"name": "Bash", "description": "private app", "parameters": {}}],
        context=[{"description": "private context", "value": "private data"}],
        credentials="private credentials",
    )
    response = api.post(_PATH, json=payload)
    events = _decode(response)
    assert [e["type"] for e in events] == [
        "RUN_STARTED",
        "TEXT_MESSAGE_START",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_CONTENT",
        "TEXT_MESSAGE_END",
        "RUN_FINISHED",
    ]
    assert events[0]["protocolVersion"] == "1.0"
    assert events[0]["runId"] == events[-1]["runId"] == "run1"
    assert events[0]["threadId"] == events[-1]["threadId"] == "thread1"
    assert events[1]["role"] == "assistant"
    assert len({e["messageId"] for e in events[1:-1]}) == 1
    assert "".join(e.get("delta", "") for e in events) == "Ahoj 🌍"
    assert "private" not in response.text

    query, request_id, kwargs = calls[0]
    assert kwargs == {"text_only": True}
    assert request_id != "run1" and not cancellation.is_registered(request_id)
    assert query.max_turns == 1 and query.include_partial_messages
    assert query.allowed_tools == query.allowed_skills == query.allowed_agents == []
    assert query.allowed_mcp_servers == [] and query._memory_scopes == frozenset()
    assert query.resume is None and query.files is None and query.team_id is None
    assert query.model is None and "private" not in query.prompt
    assert json.loads(query.prompt.split("\n", 1)[1]) == [
        {"role": "user", "content": "First turn"},
        {"role": "assistant", "content": "Previous answer"},
        {"role": "user", "content": "Finish\nit"},
    ]


def test_limits_keep_newest_complete_turns_without_reusing_state(api, calls):
    history = [
        {"role": "user", "id": f"u{i}", "content": f"old{i:02d} " + "x" * 1000} for i in range(40)
    ]
    api.post(_PATH, json=_input(messages=history))
    api.post(_PATH, json=_input())
    prompt = calls[0][0].prompt
    assert "old39" in prompt and "old08" not in prompt
    assert "old39" not in calls[1][0].prompt
    assert calls[0][1] != calls[1][1]


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"runId": "x", "forwardedProps": "private"}, 422),
        (_input(messages=[]), 422),
        (_input(" "), 422),
        (_input(runId="x" * 257), 422),
        (_input(threadId=""), 422),
        (_input(messages=[{"id": "a", "role": "assistant", "content": "private"}]), 422),
        (_input(resume=[{"interruptId": "i", "status": "resolved"}]), 422),
        (_input([{"type": "image", "source": {"type": "url", "value": "private"}}]), 422),
        (_input("x" * 32_001), 413),
        (_input(state="x" * 1_048_576), 413),
    ],
)
def test_invalid_or_unsupported_requests_are_not_forwarded(api, calls, payload, status):
    response = api.post(_PATH, json=payload)
    assert response.status_code == status
    assert "private" not in response.text
    assert not calls


@pytest.mark.parametrize(
    ("result", "terminal"),
    [
        ({"type": "result", "result": "Result only"}, "RUN_FINISHED"),
        ({"type": "result", "subtype": "error_max_turns", "result": "private"}, "RUN_ERROR"),
        ({"type": "result", "is_error": True, "result": "private"}, "RUN_ERROR"),
        ({"type": "result"}, "RUN_ERROR"),
        ({"type": "error", "error": "private"}, "RUN_ERROR"),
        ({"type": "error", "error": "cancelled by user"}, "RUN_FINISHED"),
        ({"type": "status", "data": "private"}, "RUN_ERROR"),
    ],
)
def test_terminal_outcomes(api, monkeypatch, result, terminal):
    async def run(*args, **kwargs):
        yield json.dumps(result)

    monkeypatch.setattr(ag_ui, "run_agent_in_sandbox", run)
    response = api.post(_PATH, json=_input())
    events = _decode(response)
    assert events[-1]["type"] == terminal
    assert "private" not in response.text
    if result.get("result") == "Result only":
        assert events[2]["delta"] == "Result only"
    elif terminal == "RUN_FINISHED":
        assert events[-1]["outcome"] == {"type": "cancelled"}


def test_failure_after_output_closes_message_and_hides_provider_details(api, monkeypatch):
    async def run(*args, **kwargs):
        yield json.dumps(_delta("In progress"))
        raise RuntimeError("private data")

    monkeypatch.setattr(ag_ui, "run_agent_in_sandbox", run)
    response = api.post(_PATH, json=_input())
    events = _decode(response)
    assert [e["type"] for e in events[-2:]] == ["TEXT_MESSAGE_END", "RUN_ERROR"]
    assert "private" not in response.text


def test_missing_server_configuration_never_echoes_request(api, calls, monkeypatch):
    monkeypatch.delenv("E2B_API_KEY")
    response = api.post(_PATH, json=_input("private data"))
    assert response.status_code == 503
    assert "private" not in response.text and not calls


def test_silent_sandbox_has_heartbeat_and_hard_deadline(api, monkeypatch):
    closed = []
    events = ag_ui._events
    response_type = ag_ui.EventSourceResponse

    async def stalled(query, request_id, **kwargs):
        try:
            await asyncio.Event().wait()
            yield "never"
        finally:
            closed.append(request_id)

    def shorten_deadline(query, *args):
        return events(query.model_copy(update={"timeout": 0.05}), *args)

    def shorten_ping(*args, **kwargs):
        assert kwargs["ping"] == 15
        kwargs["ping"] = 0.002
        return response_type(*args, **kwargs)

    monkeypatch.setattr(ag_ui, "run_agent_in_sandbox", stalled)
    monkeypatch.setattr(ag_ui, "_events", shorten_deadline)
    monkeypatch.setattr(ag_ui, "EventSourceResponse", shorten_ping)
    response = api.post(_PATH, json=_input())
    assert ": ping" in response.text
    assert _decode(response)[-1]["code"] == "TIMEOUT"
    assert len(closed) == 1 and not cancellation.is_registered(closed[0])


def test_disconnect_stops_waiting_sandbox(local_app, valid_token, monkeypatch):
    started = asyncio.Event()
    closed = asyncio.Event()
    ids = []

    async def run(query, request_id, **kwargs):
        ids.append(request_id)
        try:
            yield json.dumps(_delta("Working"))
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(ag_ui, "run_agent_in_sandbox", run)

    async def disconnect():
        body = json.dumps(_input()).encode()
        frames = []

        async def receive():
            nonlocal body
            if body:
                data, body = body, b""
                return {"type": "http.request", "body": data}
            await started.wait()
            return {"type": "http.disconnect"}

        async def send(frame):
            frames.append(frame)

        scope = {
            "type": "http",
            "method": "POST",
            "path": _PATH,
            "query_string": b"",
            "headers": [(b"authorization", f"Bearer {valid_token}".encode())],
        }
        await asyncio.wait_for(local_app(scope, receive, send), timeout=2)
        assert any(b"Working" in f.get("body", b"") for f in frames)
        assert not any(b"RUN_FINISHED" in f.get("body", b"") for f in frames)

    asyncio.run(disconnect())
    assert closed.is_set() and not cancellation.is_registered(ids[0])
