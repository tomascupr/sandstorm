"""Exercise the actual HTTP and SSE clients with no network connections."""

import asyncio
import json
from functools import partial

import httpx
import pytest

from sandstorm.client import SandstormClient


def _transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))


async def _collect(client, **kwargs):
    return [event async for event in client.query("test prompt", **kwargs)]


def test_health_and_query_require_an_active_context(monkeypatch):
    _transport(monkeypatch, lambda request: httpx.Response(200, json={"status": "ok"}))

    async def check():
        client = SandstormClient("https://example.com")
        with pytest.raises(RuntimeError, match="async with"):
            await _collect(client)
        async with client:
            assert await client.health() == {"status": "ok"}
            with pytest.raises(RuntimeError, match="already active"):
                async with client:
                    pytest.fail("Nested use must leave the outer connection open")
            assert await client.health() == {"status": "ok"}
        with pytest.raises(RuntimeError, match="async with"):
            await client.health()
        with pytest.raises(RuntimeError, match="async with"):
            await _collect(client)
        async with client:
            assert await client.health() == {"status": "ok"}

    asyncio.run(check())


def test_query_serializes_settings_and_decodes_split_unicode_and_file_events(monkeypatch):
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            text = (
                ": ping\r\n\r\n"
                'data: {"type":"assistant","message":{"content":['
                '{"type":"text","text":"Dobré "},{"type":"tool_use"},'
                '{"type":"text","text":"ráno"}]}}\r\n\r\n'
                'data: {"type":"result","subtype":"success"}\r\n\r\n'
                'data: {"type":"file","name":"report.pdf","data":"YWJj"}\r\n\r\n'
            )
            for byte in text.encode():
                yield bytes((byte,))

    settings = {
        "model": "sonnet",
        "max_turns": 3,
        "timeout": 60,
        "files": {"notes.txt": "hello"},
        "allowed_tools": ["Read"],
    }

    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://example.com/api/query"
        assert request.headers["authorization"] == "Bearer test-key"
        assert request.headers["accept"] == "text/event-stream"
        assert json.loads(request.content) == {"prompt": "test prompt", **settings}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

    _transport(monkeypatch, handle)

    async def check():
        async with SandstormClient("https://example.com/api/", api_key="test-key") as client:
            return await _collect(client, **settings)

    events = asyncio.run(check())
    assert [event.type for event in events] == ["assistant", "result", "file"]
    assert events[0].text == "Dobré ráno" and events[1].text is None
    assert events[2].data["data"] == "YWJj"


@pytest.mark.parametrize("status", [401, 422, 503])
def test_query_surfaces_http_failures_before_decoding_sse(monkeypatch, status):
    _transport(monkeypatch, lambda request: httpx.Response(status, json={"detail": "rejected"}))

    async def check():
        async with SandstormClient("https://example.com") as client:
            await _collect(client)

    with pytest.raises(httpx.HTTPStatusError) as error:
        asyncio.run(check())
    assert error.value.response.status_code == status


def test_malformed_events_do_not_hide_a_later_error(monkeypatch):
    data = (
        "data: not-json\n\ndata: null\n\ndata: []\n\n"
        'data: {"type":"assistant","message":{"content":[null,{"type":"text"}]}}\n\n'
        'data: {"type":"assistant","message":null}\n\n'
        'data: {"type":"error","error":"Agent stopped"}\n\n'
    )
    _transport(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"Content-Type": "text/event-stream"}, text=data
        ),
    )

    async def check():
        async with SandstormClient("https://example.com") as client:
            return [
                event.text if event.type == "assistant" else event.type
                async for event in client.query("test")
            ]

    assert asyncio.run(check()) == [None, None, "error"]
