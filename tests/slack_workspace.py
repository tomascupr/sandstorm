"""Local Slack workspace for real Bolt event routing, approvals and knowledge checks."""

import asyncio
import json

import pytest
from slack_bolt.context.respond.async_respond import AsyncRespond
from slack_bolt.request.async_request import AsyncBoltRequest
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from sandstorm import cancellation, slack
from sandstorm.store import RunStore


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


SUCCESS = {"type": "result", "subtype": "success", "num_turns": 2, "total_cost_usd": 0.02}


class Workspace:
    """Replace only the Slack and sandbox network boundaries."""

    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        self.calls = []
        self.runs = []
        self.responded = []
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

        async def record(_respond, **kwargs):
            self.responded.append(kwargs)

        monkeypatch.setattr(AsyncRespond, "__call__", record)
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


async def action(w, button, *, user="U1", team="T1", channel="C1", thread="100.001"):
    body = {
        "type": "block_actions",
        "api_app_id": "A1",
        "team": {"id": team},
        "user": {"id": user, "team_id": team},
        "channel": {"id": channel},
        "message": {"thread_ts": thread},
        "actions": [button],
        "response_url": "https://hooks.slack.invalid/test",
    }
    res = await w.app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))
    assert res.status == 200


def member(user="U1", **changes):
    return {
        "id": user,
        "team_id": "T1",
        "is_restricted": False,
        "is_ultra_restricted": False,
        "is_bot": False,
        "deleted": False,
        **changes,
    }


def public(channel="C1", **changes):
    return {
        "id": channel,
        "is_channel": True,
        "is_member": True,
        "is_private": False,
        "is_archived": False,
        "is_shared": False,
        "context_team_id": "T1",
        **changes,
    }


def evidence(channel="C1", ts="1720001000.000555", text="Decision: Atlas launches on Friday."):
    return {**message(text, channel=channel, ts=ts, user="U2"), "type": "message", "team": "T1"}


def link(channel, ts):
    return f"https://work.slack.com/archives/{channel}/p{ts.replace('.', '')}"


@pytest.fixture(name="w")
def knowledge_workspace(monkeypatch, tmp_path):
    w = Workspace(monkeypatch, tmp_path)
    w.events = [{**SUCCESS, "result": "Here is the decision [1]."}]
    w.responses["conversations.info"] = lambda p: {"channel": public(p["channel"])}
    w.responses["users.info"] = lambda p: {"user": member(p["user"])}
    w.responses["reactions.get"] = {"channel": "C1", "message": evidence()}
    w.responses["chat.getPermalink"] = lambda p: {"permalink": link(p["channel"], p["message_ts"])}
    return w


def command(w, text, *, user="U2", channel="D1", name="/brain"):
    payload = {
        "team_id": "T1",
        "channel_id": channel,
        "user_id": user,
        "api_app_id": "A1",
        "command": name,
        "text": text,
        "response_url": "https://hooks.slack.invalid/test",
    }
    before = len(w.responded)
    result = asyncio.run(w.app.async_dispatch(AsyncBoltRequest(body=payload, mode="socket_mode")))
    assert result.status == 200 and len(w.responded) == before + 1
    return w.responded[-1]
