"""Own the routes, scheduler and background runs of one FastAPI lifespan."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import cancellation
from .models import QueryRequest
from .outcome import RunOutcome
from .sandbox import run_agent_in_sandbox
from .store import run_store
from .triggers import (
    TriggerDefinition,
    load_triggers,
    render_prompt,
    resolve_webhook_secret,
    start_cron_scheduler,
    verify_webhook_secret,
)

logger = logging.getLogger(__name__)


async def _run(trigger: TriggerDefinition, prompt: str) -> None:
    run_id = f"trigger-{trigger.name}-{uuid.uuid4().hex[:6]}"
    try:
        request = QueryRequest(
            prompt=prompt,
            output_format={},
            team_id="__trigger__",
            user_id=trigger.name,
        )
    except ValueError:
        # A validation exception may include the full incoming payload.
        logger.error("[%s] trigger %s: invalid prompt or provider settings", run_id, trigger.name)
        return
    run_store.create(
        id=run_id,
        prompt=prompt,
        model=None,
        team_id=request.team_id,
        user_id=request.user_id,
        raw_prompt=prompt,
    )
    cancellation.register_run(run_id)
    outcome = RunOutcome()
    try:
        async for line in run_agent_in_sandbox(request, run_id):
            outcome.consume(line)
    except asyncio.CancelledError:
        outcome.error = "Worker stopped"
        raise
    except Exception as exc:
        logger.error("[%s] trigger %s failed (%s)", run_id, trigger.name, type(exc).__name__)
        outcome.error = "trigger execution failed"
    finally:
        cancellation.unregister_run(run_id)
        outcome.finish(run_store, run_id)


def _webhook_handler(
    trigger: TriggerDefinition,
    secret: str | None,
    submit: Callable[[TriggerDefinition, str], None],
):
    async def handle(request: Request) -> JSONResponse:
        if not verify_webhook_secret(secret, request.headers.get("x-sandstorm-trigger-secret")):
            return JSONResponse({"error": "invalid trigger secret"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        prompt = render_prompt(
            trigger.prompt,
            body=body if isinstance(body, dict) else {"raw": body},
            headers=dict(request.headers),
        )
        submit(trigger, prompt)
        return JSONResponse({"status": "accepted", "trigger": trigger.name}, status_code=202)

    return handle


@asynccontextmanager
async def active_triggers(app: FastAPI, config: dict | None) -> AsyncIterator[set[asyncio.Task]]:
    """Stop only this server's work and remove its trigger routes on exit."""
    try:
        triggers = load_triggers(config or {})
    except ValueError as exc:
        logger.error("Invalid triggers in sandstorm.json: %s", exc)
        triggers = []

    tasks: set[asyncio.Task] = set()

    def submit(trigger: TriggerDefinition, prompt: str) -> None:
        # Keep a strong reference, without serializing co-scheduled runs.
        task = asyncio.create_task(_run(trigger, prompt))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def fire_cron(trigger: TriggerDefinition) -> None:
        submit(trigger, trigger.prompt)

    mounted = []
    try:
        for trigger in triggers:
            if trigger.type != "webhook":
                continue
            try:
                secret = resolve_webhook_secret(trigger.secret)
            except ValueError as exc:
                logger.error("Webhook trigger %r disabled: %s", trigger.name, exc)
                continue
            app.add_api_route(
                trigger.path or "",
                _webhook_handler(trigger, secret, submit),
                methods=["POST"],
                name=f"trigger_{trigger.name}",
                summary=f"Sandstorm trigger: {trigger.name}",
            )
            mounted.append(app.routes[-1])
            app.openapi_schema = None
            logger.info("Mounted webhook trigger %s at %s", trigger.name, trigger.path)
        scheduler = await start_cron_scheduler(triggers, fire_cron)
        if scheduler is not None:
            tasks.add(scheduler)
        yield tasks
    finally:
        for route in mounted:
            app.routes.remove(route)
            app.openapi_schema = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
