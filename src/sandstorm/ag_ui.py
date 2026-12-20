"""Stateless, text-only AG-UI transport for OpenBot and other AG-UI clients."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing

from ag_ui.core import (
    AssistantMessage,
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedCancelledOutcome,
    RunFinishedEvent,
    RunStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    UserMessage,
)
from ag_ui.encoder import EventEncoder
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sse_starlette.sse import EventSourceResponse

from . import cancellation
from .auth import verify_api_token
from .config import load_sandstorm_config
from .models import QueryRequest
from .outcome import RunOutcome
from .sandbox import _text_delta, run_agent_in_sandbox

router = APIRouter(tags=["AG-UI"])
_MAX_BODY = 1_048_576
_MAX_MESSAGES = 32
_MAX_CHARS = 32_000


async def _read_run(request: Request) -> RunAgentInput:
    # Parse after authentication. FastAPI's default validation response can echo
    # forwardedProps, which may contain a connected client's own credentials.
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_BODY:
            raise HTTPException(413, "AG-UI request exceeds 1 MiB.")
        body.extend(chunk)
    try:
        run = RunAgentInput.model_validate_json(body)
    except ValidationError:
        raise HTTPException(422, "Invalid AG-UI RunAgentInput.") from None
    if not all(value.strip() and len(value) <= 256 for value in (run.thread_id, run.run_id)):
        raise HTTPException(422, "Provide threadId and runId of at most 256 characters.")
    if run.resume:
        raise HTTPException(422, "This endpoint does not resume interrupted runs.")
    return run


def _text(message: UserMessage | AssistantMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    parts = message.content or []
    if any(part.type != "text" for part in parts):
        return ""
    return "\n".join(part.text for part in parts if part.type == "text")


def _prompt(run: RunAgentInput) -> str:
    if not run.messages or not isinstance(run.messages[-1], UserMessage):
        raise HTTPException(422, "End messages with a user text request.")
    turns = []
    remaining = _MAX_CHARS
    for message in reversed(run.messages[-_MAX_MESSAGES:]):
        if not isinstance(message, UserMessage | AssistantMessage):
            continue
        content = _text(message) if not message.subagent_run_id else ""
        if not content.strip():
            if not turns:
                raise HTTPException(422, "Provide a nonempty, text-only user request.")
            continue
        if len(content) > remaining:
            if not turns:
                raise HTTPException(413, "User request exceeds 32,000 characters.")
            break
        remaining -= len(content)
        turns.append({"role": message.role, "content": content})
    # All text stays at user privilege. Client tools, system messages, state,
    # credentials and workspace identifiers never become runtime configuration.
    return (
        "Answer the last user request in this conversation. Earlier turns are context only. "
        "You have no tools, workspace access or files.\n"
        + json.dumps(turns[::-1], ensure_ascii=False)
    )


async def _events(query: QueryRequest, thread_id: str, run_id: str) -> AsyncIterator[bytes]:
    encoder = EventEncoder()

    def frame(event: BaseEvent) -> bytes:
        # sse-starlette passes bytes through. Strings would be framed a second time.
        return encoder.encode(event).encode("utf-8")

    yield frame(RunStartedEvent(thread_id=thread_id, run_id=run_id, protocol_version="1.0"))
    # Client IDs are for display only. Reusing an ID cannot connect to another live run.
    request_id = uuid.uuid4().hex
    message_id = uuid.uuid4().hex
    signal = cancellation.register_run(request_id)
    outcome = RunOutcome()
    started = False
    failed = False
    timed_out = False
    try:
        deadline = asyncio.get_running_loop().time() + (query.timeout or 300)
        async with aclosing(run_agent_in_sandbox(query, request_id, text_only=True)) as stream:
            while True:
                async with asyncio.timeout_at(deadline):
                    line = await anext(stream, None)
                if line is None:
                    break
                event = outcome.consume(line)
                if outcome.error or signal.is_set():
                    continue
                delta = _text_delta(event)
                text = delta["event"]["delta"]["text"] if delta else None
                if not started and event.get("type") == "result":
                    text = event.get("result")
                if not isinstance(text, str) or not text:
                    continue
                if not started:
                    started = True
                    yield frame(TextMessageStartEvent(message_id=message_id, role="assistant"))
                yield frame(TextMessageContentEvent(message_id=message_id, delta=text))
    except TimeoutError:
        timed_out = True
    except Exception:
        failed = True
    finally:
        cancellation.unregister_run(request_id)

    if started:
        yield frame(TextMessageEndEvent(message_id=message_id))
    if signal.is_set() or outcome.error == "cancelled by user":
        yield frame(
            RunFinishedEvent(
                thread_id=thread_id, run_id=run_id, outcome=RunFinishedCancelledOutcome()
            )
        )
    elif timed_out:
        yield frame(RunErrorEvent(code="TIMEOUT", message="Sandstorm exceeded the time limit."))
    elif failed or outcome.terminal_error or not started:
        yield frame(
            RunErrorEvent(code="RUN_FAILED", message="Sandstorm could not finish the run.")
        )
    else:
        yield frame(RunFinishedEvent(thread_id=thread_id, run_id=run_id))


@router.post(
    "/ag-ui",
    summary="Run a stateless AG-UI text conversation",
    response_class=EventSourceResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
async def run_agent(request: Request, token: str | None = Depends(verify_api_token)):
    """Send an AG-UI RunAgentInput. Requires server authentication even on local deployments."""
    if not token:
        raise HTTPException(503, "Configure SANDSTORM_API_KEY to enable AG-UI.")
    run = await _read_run(request)
    prompt = _prompt(run)
    try:
        config = load_sandstorm_config() or {}
        query = QueryRequest(
            prompt=prompt,
            anthropic_api_key=None,
            e2b_api_key=None,
            openrouter_api_key=None,
            model=None,
            files=None,
            timeout=config.get("timeout", 300),
            max_turns=1,
            include_partial_messages=True,
            allowed_tools=[],
            allowed_agents=[],
            allowed_mcp_servers=[],
            allowed_skills=[],
            output_format={},
        )
        query._memory_scopes = frozenset()
    except ValueError:
        raise HTTPException(503, "Check the Sandstorm server configuration.") from None
    return EventSourceResponse(
        _events(query, run.thread_id, run.run_id),
        ping=15,
        send_timeout=30,
        headers={"Cache-Control": "no-store"},
    )
