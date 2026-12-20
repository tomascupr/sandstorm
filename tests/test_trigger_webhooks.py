"""Exercise mounted inbound webhook routes without any outbound calls."""

import asyncio
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from sandstorm import main, trigger_runtime
from sandstorm.triggers import load_triggers


def webhook(name, secret):
    return {
        "name": name,
        "type": "webhook",
        "path": f"/triggers/{name}",
        "secret": secret,
        "prompt": " ".join(
            [
                "{{body.title}} {{headers.x-event-id}}",
                "{{headers.x-sandstorm-trigger-secret}} {{headers.authorization}}",
                "{{headers.cookie}} {{headers.x-api-key}} {{headers.x-auth-token}}",
                "{{headers.webhook-signature}}",
            ]
        ),
    }


@pytest.fixture
def post(monkeypatch, test_env):
    recorded = Mock()
    monkeypatch.setattr(trigger_runtime, "run_store", recorded)
    prompts = []

    async def run(request, request_id):
        prompts.append(request.prompt)
        yield '{"type":"result","subtype":"success"}'

    monkeypatch.setattr(trigger_runtime, "run_agent_in_sandbox", run)

    async def send(config, calls):
        server = FastAPI()
        statuses = []
        async with (
            trigger_runtime.active_triggers(server, {"triggers": config}) as tasks,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server), base_url="http://test"
            ) as client,
        ):
            for name, secret in calls:
                headers = {
                    "X-Event-ID": "event-001",
                    "Authorization": "Bearer private",
                    "Cookie": "private",
                    "X-API-Key": "private",
                    "X-Auth-Token": "private",
                    "Webhook-Signature": "private",
                }
                if secret is not None:
                    headers["X-Sandstorm-Trigger-Secret"] = secret
                response = await client.post(
                    f"/triggers/{name}", headers=headers, json={"title": "Q&A"}
                )
                statuses.append(response.status_code)
            await asyncio.gather(*tasks)
        return statuses, prompts, recorded

    return send


def test_secrets_stay_bound_to_each_route_and_out_of_prompts(post, monkeypatch, caplog):
    monkeypatch.setenv("INCOMING_SECRET", "from-env")
    config = [webhook("issues", "${INCOMING_SECRET}"), webhook("orders", "literal")]
    statuses, prompts, recorded = asyncio.run(
        post(
            config,
            [
                ("issues", None),
                ("issues", "${INCOMING_SECRET}"),
                ("issues", "literal"),
                ("orders", "from-env"),
                ("issues", "from-env"),
                ("orders", "literal"),
            ],
        )
    )
    assert statuses == [401, 401, 401, 401, 202, 202]
    safe = (
        '<trigger_value path="body.title">Q&amp;A</trigger_value> '
        '<trigger_value path="headers.x-event-id">event-001</trigger_value>'
    )
    assert [prompt.strip() for prompt in prompts] == [safe, safe]
    assert [call.kwargs["raw_prompt"] for call in recorded.create.call_args_list] == prompts
    assert "literal" not in repr(load_triggers({"triggers": config}))
    assert "from-env" not in caplog.text


@pytest.mark.parametrize("value", [None, "", "   "])
def test_unresolved_reference_disables_only_its_own_route(value, monkeypatch, post, caplog):
    monkeypatch.delenv("INCOMING_SECRET", raising=False)
    if value is not None:
        monkeypatch.setenv("INCOMING_SECRET", value)
    statuses, prompts, _ = asyncio.run(
        post(
            [webhook("issues", "${INCOMING_SECRET}"), webhook("orders", "literal")],
            [("issues", None), ("issues", "${INCOMING_SECRET}"), ("orders", "literal")],
        )
    )
    assert statuses == [404, 404, 202]
    assert len(prompts) == 1
    assert "'issues' disabled" in caplog.text


def test_malformed_reference_does_not_expose_embedded_value(post, caplog):
    invalid = "${INCOMING_SECRET:-sensitive}"
    statuses, prompts, _ = asyncio.run(post([webhook("issues", invalid)], [("issues", invalid)]))
    assert statuses == [404]
    assert not prompts
    assert "sensitive" not in caplog.text


def test_shutdown_drains_a_trigger_even_after_the_agent_result(monkeypatch, test_env_no_auth):
    """The SDK can publish its result before file delivery and sandbox cleanup."""
    from sandstorm import cancellation

    async def exercise():
        server = FastAPI()
        started, released = asyncio.Event(), asyncio.Event()
        config = {"triggers": [webhook("orders", "local")]}
        monkeypatch.setattr(main, "load_sandstorm_config", lambda: config)

        async def running(request, request_id):
            try:
                yield '{"type":"result","subtype":"success","num_turns":2}'
                started.set()
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                released.set()

        monkeypatch.setattr(trigger_runtime, "run_agent_in_sandbox", running)
        async with (
            main.lifespan(server),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server), base_url="http://test"
            ) as client,
        ):
            response = await client.post(
                "/triggers/orders", headers={"X-Sandstorm-Trigger-Secret": "local"}, json={}
            )
            assert response.status_code == 202
            await asyncio.wait_for(started.wait(), 2)
            run_id = main.run_store.list()[0]["id"]
            assert cancellation.is_registered(run_id)
        assert released.is_set()
        assert not cancellation.is_registered(run_id)
        run = main.run_store.get(run_id)
        assert run.status == "error" and run.error == "Worker stopped" and run.num_turns == 2

    asyncio.run(exercise())


def test_restarting_the_same_server_removes_old_routes_and_secrets(monkeypatch):
    async def exercise():
        server = FastAPI()
        baseline = list(server.routes)
        config = {"triggers": [webhook("orders", "old")]}
        monkeypatch.setattr(main, "load_sandstorm_config", lambda: config)
        async with main.lifespan(server):
            assert "/triggers/orders" in server.openapi()["paths"]
        assert server.routes == baseline
        config["triggers"].clear()
        async with main.lifespan(server):
            assert "/triggers/orders" not in server.openapi()["paths"]
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server), base_url="http://test"
            ) as client:
                response = await client.post("/triggers/orders", json={})
            assert response.status_code == 404

    asyncio.run(exercise())
